"""Legacy combined-process supervisor, separate from Flask route registration.

Preserves the existing combined runtime until the PostgreSQL cutover. Independent
roles must use a shared authoritative database, never separate SQLite copies.
"""
import logging
import os
import time
from pathlib import Path
from threading import Lock, Thread

logger = logging.getLogger(__name__)

_api_worker_lock = Lock()
_api_worker_proc = None
_api_stopping = False


def stop_api_server():
    global _api_worker_proc, _api_stopping
    _api_stopping = True
    with _api_worker_lock:
        proc = _api_worker_proc
        _api_worker_proc = None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _learning_sync_worker(server):
    from threading import Event
    try:
        for owner, chats in server.chat_store.all_chats():
            for chat in chats:
                server.learning_store.capture_chat(owner, chat)
    except Exception:
        logger.exception("Initial chat-learning import failed")
    signature = None
    while not _api_stopping:
        try:
            current = server.kurtex_db.get_version("cases_version", server.DATA_DIR)
            if current != signature:
                cases, stale = server.case_snapshot.read(server.DATA_DIR / "cases.json")
                if not stale:
                    server.fleet_knowledge_store.ingest_cases([c for c in cases if not server.is_testing(c)])
                    signature = current
        except Exception:
            logger.exception("Case-learning sync failed")
        Event().wait(60)


def run_api_server(server=None):
    if server is None:
        from api import server
    """Run a threaded production WSGI worker alongside Telegram polling."""
    global _api_worker_proc, _api_stopping
    import atexit
    atexit.register(stop_api_server)
    _api_stopping = False
    Thread(target=_learning_sync_worker, args=(server,), daemon=True, name="maintenance-learning-sync").start()
    from backend.storage import release_plans
    Thread(target=release_plans.run_worker, args=(server.DATA_DIR,), daemon=True, name="planned-updates").start()
    parts_ai = server._parts_manual_ai_call if server.CLOUDFLARE_ACCOUNT_ID and server.CLOUDFLARE_API_TOKEN else None
    from backend.storage import parts_import_jobs
    parts_import_jobs.start_worker(parts_ai)
    from backend.storage.parts_enrichment_jobs import run_worker as run_parts_enrichment
    Thread(target=run_parts_enrichment, args=(parts_ai,), daemon=True, name="parts-interactive-enrichment").start()
    from backend.storage.parts_catalog_maintenance import run_worker as run_parts_maintenance
    Thread(target=run_parts_maintenance, daemon=True, name="parts-catalog-maintenance").start()
    from backend.ai.parts.benchmark import run as run_parts_benchmark
    Thread(target=run_parts_benchmark, daemon=True, name="parts-benchmark").start()
    if os.getenv("KURTEX_API_SERVER", "gunicorn").lower() == "werkzeug":
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        server.app.run(host="0.0.0.0", port=server.API_PORT, debug=False, use_reloader=False, threaded=True)
        return
    import subprocess, sys
    command = [
        sys.executable, "-m", "gunicorn", "api.server:app",
        "--bind", f"0.0.0.0:{server.API_PORT}",
        "--worker-class", "gthread", "--workers", "1", "--threads", "32",
        "--timeout", "120", "--graceful-timeout", "25",
    ]
    while not _api_stopping:
        try:
            with _api_worker_lock:
                if _api_stopping:
                    break
                worker = subprocess.Popen(command, cwd=str(Path(__file__).resolve().parents[1]))
                _api_worker_proc = worker
            status = worker.wait()
            with _api_worker_lock:
                if _api_worker_proc is worker:
                    _api_worker_proc = None
            if _api_stopping:
                break
            logger.error("Kurtex API worker exited (%s); restarting shortly.", status)
        except OSError:
            logger.exception("Unable to launch Kurtex API worker")
        if not _api_stopping:
            time.sleep(3)


def start_api_thread(server=None):
    if server is None:
        from api import server
    from backend.storage import attachment_bucket
    if attachment_bucket.enabled():
        Thread(target=attachment_bucket.run_maintenance,args=(server.DATA_DIR / "workspace_uploads",),daemon=True,name="attachment-bucket-maintenance").start()
    Thread(target=run_api_server, args=(server,), daemon=True, name="kurtex-api").start()
    logger.info("Kurtex API started on port %s", server.API_PORT)
