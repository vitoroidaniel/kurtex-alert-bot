"""Test concurrent document writes and transactional worker effects on real PostgreSQL."""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor

from psycopg import sql
from backend.infrastructure.durable_jobs import JobQueue
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.postgres_documents import DocumentConflict, PostgresDocuments
from backend.infrastructure.transactional_worker import TransactionalWorker
from backend.infrastructure.validation_probe import settings


def run():
    url, _, private = settings()
    core = "kurtex_core_" + uuid.uuid4().hex
    jobs = "kurtex_jobs_" + uuid.uuid4().hex
    table = sql.Identifier(core, "kv_state")
    effects = sql.Identifier(jobs, "effects")
    with Postgres(url, private_only=private) as pg:
        queue = JobQueue(pg, jobs)
        with pg.transaction() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(core)))
            conn.execute(sql.SQL("CREATE TABLE {} (key text PRIMARY KEY,version bigint NOT NULL,data_json text NOT NULL)").format(table))
            # Mimic a verified core-domain import with non-ASCII and legacy JSON.
            conn.execute(sql.SQL("INSERT INTO {} VALUES(%s,7,%s)").format(table),
                         ("document:knowledge-notes", '[{"note":"Synthetic café"}]'))
        try:
            repo = PostgresDocuments(pg, core)
            assert repo.get("document:knowledge-notes") == {"version": 7, "value": [{"note": "Synthetic café"}]}
            assert repo.create("document:preferences", {"theme": "dark"})["version"] == 1
            def edit(i):
                try:
                    return repo.replace("document:knowledge-notes", [{"note": str(i)}], expected_version=7)
                except DocumentConflict:
                    return None
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(edit, range(12)))
            assert sum(r is not None for r in results) == 1
            assert repo.get("document:knowledge-notes")["version"] == 8
            queue.initialize()
            with pg.transaction() as conn:
                conn.execute(sql.SQL("CREATE TABLE {} (id text PRIMARY KEY)").format(effects))
                queue.enqueue(conn, "ok", "store", {})
                queue.enqueue(conn, "bad", "fail", {}, max_attempts=1)
                queue.enqueue(conn, "unknown", "unsupported", {}, max_attempts=1)

            def store(conn, job):
                conn.execute(sql.SQL("INSERT INTO {} VALUES(%s)").format(effects), (job["id"],))
            def fail(conn, job):
                store(conn, job)
                raise RuntimeError("synthetic rollback")

            worker = TransactionalWorker(queue, {"store": store, "fail": fail})
            with ThreadPoolExecutor(max_workers=3) as pool:
                outcomes = list(pool.map(lambda _: worker.run_once(), range(3)))
            assert sorted(outcomes) == ["done", "retry", "retry"]
            assert worker.run_once() == "idle"
            assert queue.stats()=={"pending":0,"running":0,"done":1,"dead":2,"expired_leases":0}
            with pg.transaction(read_only=True) as conn:
                assert conn.execute(sql.SQL("SELECT id FROM {}").format(effects)).fetchall() == [{"id": "ok"}]
                rows = conn.execute(sql.SQL("SELECT id,state FROM {} ORDER BY id").format(queue.table)).fetchall()
                assert rows == [{"id":"bad","state":"dead"},{"id":"ok","state":"done"},{"id":"unknown","state":"dead"}]
            return {"document_concurrent_writers":12,"document_successful_writes":1,
                    "imported_version_preserved":True,"worker_effect_atomic":True,
                    "failed_effect_rolled_back":True,"unknown_job_dead_lettered":True}
        finally:
            with pg.transaction() as conn:
                conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(jobs)))
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(core)))


if __name__ == "__main__":
    print("[DOCUMENT AND WORKER REHEARSAL] " + json.dumps(run(), sort_keys=True))
