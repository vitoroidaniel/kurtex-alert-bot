"""Reconcile native domain tables using real backup data only, in a disposable database.

No bot startup, application routes, generated records, or writes to active
application tables. AI media verification remains mandatory and reports failures.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid

from backend.infrastructure.real_archive_rehearsal import isolated_database
from backend.infrastructure.recovery_runtime import latest_point
from backend.storage.backup_ops import client, download
from backend.infrastructure import case_domain_migration as cases
from backend.infrastructure import core_domain_migration as core
from backend.infrastructure import sheets_migration as sheets
from backend.infrastructure import ai_domain_migration as ai
from backend.infrastructure import security_domain_migration as security
from backend.infrastructure import auxiliary_domain_migration as aux
from backend.infrastructure.full_snapshot_rehearsal import preflight
from backend.storage.migration_inventory import inventory


class SingleConnection:
    """Adapter for migration transaction boundaries inside a disposable DB."""
    def __init__(self, conn):
        from psycopg.rows import dict_row
        conn.commit()
        conn.row_factory = dict_row
        self.conn = conn

    @contextmanager
    def transaction(self, read_only=False):
        with self.conn.transaction():
            if read_only:
                self.conn.execute("SET TRANSACTION READ ONLY")
            yield self.conn


def run():
    store, bucket = client()
    try:
        point = latest_point(store, bucket)
        with tempfile.TemporaryDirectory(prefix="kurtex-native-") as tmp:
            root = Path(tmp)
            for item in point["files"]:
                download(store, bucket, item, root / item["name"])
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps(point), encoding="utf-8")
            before = inventory(root, manifest)
            preflight(before)
            suffix = uuid.uuid4().hex
            schema = lambda prefix: "kurtex_" + prefix + "_" + suffix
            statuses = {}
            read_verification = {"verified":False}
            with isolated_database(os.environ["KURTEX_ARCHIVE_ADMIN_URL"]) as conn:
                pg = SingleConnection(conn)
                for name, operation in (
                    ("cases", lambda: cases.copy_and_verify(pg,cases.source_rows(root,manifest),schema("domain"))),
                    ("core", lambda: core.copy_and_verify(pg,core.load(root,manifest),schema("core"))),
                    ("sheets", lambda: sheets.copy_and_verify(pg,root,manifest,schema("sheets"))),
                    ("security", lambda: security.migrate(pg,root,manifest,schema("security"))),
                    ("auxiliary", lambda: aux.migrate(pg,root,manifest,schema("aux"))),
                    ("ai", lambda: ai.migrate(pg,root,manifest,root/"ai-media",schema("ai"))),
                ):
                    try:
                        result = operation()
                        tables = {k:v.get("count") if isinstance(v,dict) else v for k,v in result["tables"].items()}
                        statuses[name] = {"verified":result["exact_rows_verified"],"tables":tables}
                    except Exception as exc:
                        # Only sanitized exception classes; never include DB row values or secrets.
                        statuses[name] = {"verified":False,"error":type(exc).__name__}
                    print("[NATIVE DOMAIN] " + json.dumps({"domain":name,**statuses[name]},sort_keys=True),flush=True)
                if all(s["verified"] for s in statuses.values()):
                    try:
                        from backend.infrastructure.native_repository_read_verification import verify
                        read_verification={"verified":True,"repositories":verify(pg,root,suffix)}
                    except Exception as exc:
                        read_verification={"verified":False,"error":type(exc).__name__}
                    print("[NATIVE REPOSITORY READ] "+json.dumps(read_verification,sort_keys=True),flush=True)
                if inventory(root,manifest)!=before:
                    raise ValueError("Source inventory changed")
            return {"backup_created_at":point["created_at"],"database_count":len(before["databases"]),
                    "domains":statuses,"repository_read_verification":read_verification,"all_domains_verified":all(s["verified"] for s in statuses.values()),
                    "temporary_database_removed":True,"external_attachments_verified":False,
                    "application_ready":False}
    finally:
        store.close()


def main():
    if os.environ.get("KURTEX_RUNTIME")!="native-rehearsal" or os.environ.get("BOT_TOKEN") or os.environ.get("DATABASE_URL"):
        raise RuntimeError("Dedicated isolated runtime required")
    state={"finished":False}
    def job():
        try:
            result=run()
            print("[NATIVE REHEARSAL] "+json.dumps(result,sort_keys=True),flush=True)
            state["finished"]=True
        except Exception as exc:
            print("[NATIVE REHEARSAL] FAILED "+type(exc).__name__,flush=True)
            state["finished"]=True
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health/live","/health/ready"):
                self.send_error(404);return
            ok=self.path=="/health/live" or state["finished"]
            self.send_response(200 if ok else 503);self.end_headers()
            self.wfile.write(b'FINISHED' if ok else b'RUNNING')
        def log_message(self,*_):
            pass
    threading.Thread(target=job,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","8080"))),Handler).serve_forever()

if __name__=="__main__":
    main()
