"""Independent private Kurtex service runtime.

The API role is explicitly standby until native application parity is complete.
The worker owns its versioned PostgreSQL queue and supports idempotent cache
invalidation. No Telegram polling, Flask import, SQLite or synthetic jobs.
"""
import json
import logging
import os
import re
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from backend.infrastructure.cache import Cache
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.durable_jobs import JobQueue
from backend.infrastructure.fleet_knowledge_worker import FleetKnowledgeWorker, verify_worker_activation

log=logging.getLogger(__name__)
QUEUE_SCHEMA="kurtex_runtime_jobs_v1"


def cache_invalidate(cache,payload):
    keys=payload.get("keys")
    if not isinstance(keys,list) or not 1<=len(keys)<=100:
        raise ValueError("Invalid cache invalidation payload")
    if any(not isinstance(k,str) or not re.fullmatch(r"app-cache:[A-Za-z0-9:_-]{1,110}",k) for k in keys):
        raise ValueError("Only derived application cache keys can be invalidated")
    cache.client.delete(*(cache.key(k) for k in dict.fromkeys(keys)))


def run_worker(queue,cache,shutdown,state,lock):
    while not shutdown.is_set():
        job=None
        try:
            job=queue.claim(lease_seconds=60,kinds=["cache:invalidate"])
            with lock:
                state["worker_last_ok"]=time.monotonic()
            if job is None:
                shutdown.wait(2)
                continue
            cache_invalidate(cache,job["payload"])
            if not queue.complete(job["id"],job["token"]):
                log.warning("Cache job lease lost after idempotent invalidation")
        except Exception as exc:
            if job is not None:
                try:
                    queue.fail(job["id"],job["token"],"cache_invalidation_failed")
                except Exception:
                    pass
            log.warning("Background queue operation failed: %s SQLSTATE=%s",type(exc).__name__,getattr(exc,"sqlstate",None))
            shutdown.wait(5)


def main():
    from backend.infrastructure.maintenance import require_writers_enabled
    require_writers_enabled()
    logging.basicConfig(level=logging.INFO,format="%(levelname)s %(message)s")
    role=os.environ.get("KURTEX_RUNTIME")
    expected={"api-standby":"kurtex-api","worker":"kurtex-worker"}
    if role not in expected or os.environ.get("RAILWAY_SERVICE_NAME")!=expected[role]:
        raise RuntimeError("Explicit independent Railway service role required")
    if os.environ.get("BOT_TOKEN") or os.environ.get("DATABASE_URL"):
        raise RuntimeError("Do not share bot credentials or implicit database configuration")
    shutdown=threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:shutdown.set())
    signal.signal(signal.SIGINT,lambda *_:shutdown.set())
    cache=Cache(os.environ["KURTEX_REDIS_URL"],os.environ.get("KURTEX_REDIS_NAMESPACE","kurtex"),private_only=True)
    state={"database":False,"redis":False,"queue":False,"checked_at":0.0,"worker_last_ok":0.0,"knowledge_last_ok":0.0,"parts_last_ok":0.0,"job_counts":{}}
    lock=threading.Lock()
    with Postgres(os.environ["KURTEX_DATABASE_URL"],private_only=True,min_size=1,max_size=8) as pg:
        queue=None
        parts=None
        parts_thread=None
        knowledge_thread=None
        store_jobs=[]
        if role=="worker":
            native_parts=os.environ.get('KURTEX_PARTS_WORKER_ENABLED')=='1'
            native_knowledge=os.environ.get('KURTEX_FLEET_KNOWLEDGE_WORKER_ENABLED')=='1'
            # Planned posts and the bucket need no switch of their own: they run wherever the worker owns the final database.
            native=os.environ.get('KURTEX_STORAGE_ENGINE')=='postgres'
            if native_parts or native_knowledge or native:
                if not native:
                    raise RuntimeError('Business workers require explicit native application storage')
                from backend.infrastructure.native_release_gate import verify_release
                verify_release(pg,os.environ['KURTEX_NATIVE_IMPORT_ID'],os.environ['KURTEX_FINAL_MANIFEST_SHA256'],os.environ['RAILWAY_GIT_COMMIT_SHA'])
                verify_worker_activation(pg,os.environ['KURTEX_NATIVE_IMPORT_ID'],os.environ['KURTEX_FINAL_MANIFEST_SHA256'])
            queue=JobQueue(pg,QUEUE_SCHEMA,runtime=True)
            queue.initialize()
            if native_knowledge:
                knowledge=FleetKnowledgeWorker(pg,os.environ['KURTEX_NATIVE_IMPORT_ID'])
                def knowledge_progress(stamp):
                    with lock:state["knowledge_last_ok"]=stamp
                knowledge_thread=threading.Thread(target=knowledge.run,args=(shutdown,knowledge_progress),name="fleet-knowledge",daemon=True)
            if native_parts:
                from backend.infrastructure.parts_repositories import PartsRepositories
                from backend.ai.workers_ai_client import WorkersAI
                parts=PartsRepositories.from_import(pg,os.environ['KURTEX_NATIVE_IMPORT_ID'])
                ai=WorkersAI.from_environment()
                def parts_progress(stamp):
                    with lock:state["parts_last_ok"]=stamp
                parts_thread=threading.Thread(target=parts.jobs.run,args=(shutdown,ai._cf_ai if ai.configured() else None,parts_progress),name='parts-import',daemon=True)
            if native:
                from backend.infrastructure import store_workers
                from backend.infrastructure.postgres_parts_manual import PostgresPartsManual
                store_workers.choose_database(parts.catalog if parts else PostgresPartsManual(pg,'kurtex_aux_'+os.environ['KURTEX_NATIVE_IMPORT_ID']))
                store_jobs=store_workers.jobs(parts=bool(parts),ai=ai._cf_ai if parts and ai.configured() else None)
        def probe():
            while not shutdown.is_set():
                pg_ok=redis_ok=queue_ok=False
                job_counts={}
                try:
                    with pg.transaction(read_only=True) as conn:
                        pg_ok=conn.execute("SELECT 1 AS alive").fetchone()["alive"]==1
                        if queue is not None:
                            queue._verify_runtime(conn)
                            queue_ok=True
                    if queue_ok:job_counts=queue.stats()
                except Exception:
                    log.warning("PostgreSQL readiness probe failed")
                try:
                    redis_ok=bool(cache.client.ping())
                except Exception:
                    log.warning("Redis readiness probe failed")
                with lock:
                    state.update(database=pg_ok,redis=redis_ok,queue=queue_ok,checked_at=time.monotonic(),job_counts=job_counts)
                shutdown.wait(10)
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path not in ("/health/live","/health/infrastructure","/health/ready"):
                    self.send_response(503 if role=="api-standby" else 404)
                    self.end_headers()
                    return
                with lock:
                    current=dict(state)
                infrastructure=(current["database"] and current["redis"] and time.monotonic()-current["checked_at"]<30)
                ready=bool(infrastructure and role=="worker" and current["queue"] and worker.is_alive() and (parts_thread is None or parts_thread.is_alive()) and time.monotonic()-current["worker_last_ok"]<90)
                if knowledge_thread is not None:
                    ready=bool(ready and knowledge_thread.is_alive() and time.monotonic()-current["knowledge_last_ok"]<90)
                if parts_thread is not None:
                    ready=bool(ready and time.monotonic()-current["parts_last_ok"]<90)
                ready=bool(ready and all(job.alive() for job in store_jobs))
                ok=self.path=="/health/live" or (self.path=="/health/infrastructure" and infrastructure) or (self.path=="/health/ready" and ready)
                self.send_response(200 if ok else 503)
                self.send_header("Content-Type","application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"role":role,"postgres":current["database"],"redis":current["redis"],"queue":current["queue"],"application_ready":ready,"parts_worker":bool(parts_thread and parts_thread.is_alive()),"fleet_knowledge_worker":bool(knowledge_thread and knowledge_thread.is_alive()),"store_workers":{job.name:job.alive() for job in store_jobs},"jobs":current["job_counts"]}).encode())
            def log_message(self,*_):
                pass
        worker=threading.Thread(target=run_worker,args=(queue,cache,shutdown,state,lock),daemon=True) if queue else None
        if worker:
            worker.start()
        if parts_thread:
            parts_thread.start()
        if knowledge_thread:
            knowledge_thread.start()
        for job in store_jobs:
            job.start(shutdown)
        threading.Thread(target=probe,daemon=True).start()
        server=ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","8080"))),Handler)
        server.timeout=1
        log.info("Independent runtime started: %s; no legacy database opened",role)
        try:
            while not shutdown.is_set():
                server.handle_request()
        finally:
            shutdown.set()
            server.server_close()
            if worker:
                worker.join(timeout=10)
            if parts_thread:
                parts_thread.join(timeout=10)
            if knowledge_thread:
                knowledge_thread.join(timeout=10)
            for job in store_jobs:
                job.thread.join(timeout=10)
    cache.close()


if __name__=="__main__":
    main()
