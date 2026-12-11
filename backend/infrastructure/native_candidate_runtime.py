"""Retain one verified real-data PostgreSQL candidate without changing production.

Copies the complete typed archive and native domain tables into a fresh private
database. No Telegram, no application writers, no activation, no fake data.
An online backup is not a write-frozen cutover source; the candidate must never
be promoted automatically. External media verification remains a separate gate.
"""
from datetime import datetime,timezone,timedelta
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import traceback
import uuid
from psycopg import sql

from backend.infrastructure.real_archive_rehearsal import isolated_database,transfer
from backend.infrastructure.native_rehearsal_runtime import SingleConnection
from backend.infrastructure.recovery_runtime import latest_point
from backend.infrastructure.full_snapshot_rehearsal import preflight
from backend.infrastructure import case_domain_migration as cases
from backend.infrastructure import core_domain_migration as core
from backend.infrastructure import sheets_migration as sheets
from backend.infrastructure import security_domain_migration as security
from backend.infrastructure import auxiliary_domain_migration as auxiliary
from backend.infrastructure import ai_domain_migration as ai
from backend.infrastructure.native_repository_read_verification import verify
from backend.storage.backup_ops import client,download
from backend.storage.migration_inventory import inventory
from backend.infrastructure.media_layout import ai_directory


def run():
    # Fail before importing real records if native route composition cannot load.
    from backend.infrastructure.native_services import NativeServices
    from api.native_app import create_rehearsal_app
    store,bucket=client()
    try:
        point=latest_point(store,bucket)
        age=datetime.now(timezone.utc)-datetime.fromisoformat(point["created_at"])
        if age>timedelta(hours=2) or age<timedelta(minutes=-2):
            raise ValueError("Latest online recovery point is not sufficiently recent")
        with tempfile.TemporaryDirectory(prefix="kurtex-candidate-") as tmp:
            root=Path(tmp)
            for item in point["files"]:
                download(store,bucket,item,root/item["name"])
            manifest=root/"manifest.json"
            manifest.write_text(json.dumps(point,sort_keys=True),encoding="utf-8")
            before=inventory(root,manifest)
            preflight(before)
            suffix=uuid.uuid4().hex
            schema=lambda domain:"kurtex_"+domain+"_"+suffix
            with isolated_database(os.environ["KURTEX_ARCHIVE_ADMIN_URL"],retain_verified=True) as conn:
                database=conn.execute("SELECT current_database()").fetchone()[0]
                print('[NATIVE CANDIDATE] archive reconciliation started',flush=True)
                archive=transfer(root,before,conn)
                print('[NATIVE CANDIDATE] archive reconciliation passed',flush=True)
                pg=SingleConnection(conn)
                domains={}
                for name,operation in (
                    ("cases",lambda:cases.copy_and_verify(pg,cases.source_rows(root,manifest),schema("domain"))),
                    ("core",lambda:core.copy_and_verify(pg,core.load(root,manifest),schema("core"))),
                    ("sheets",lambda:sheets.copy_and_verify(pg,root,manifest,schema("sheets"))),
                    ("security",lambda:security.migrate(pg,root,manifest,schema("security"))),
                    ("auxiliary",lambda:auxiliary.migrate(pg,root,manifest,schema("aux"))),
                    ("ai",lambda:ai.migrate(pg,root,manifest,ai_directory(root),schema("ai"))),
                ):
                    print('[NATIVE CANDIDATE] domain '+name+' started',flush=True)
                    result=operation()
                    if not result.get("exact_rows_verified"):
                        raise ValueError("Domain reconciliation failed: "+name)
                    domains[name]={k:(v.get("count") if isinstance(v,dict) else v) for k,v in result["tables"].items()}
                print("[NATIVE CANDIDATE] native reader verification started",flush=True)
                reads=verify(pg,root,suffix)
                if inventory(root,manifest)!=before:
                    raise ValueError("Source recovery inventory changed")
                if reads["case_reader"]["cases"]!=archive["cases"]:
                    raise ValueError("Archive and native case counts differ")
                report={"database":database,"import_id":suffix,"backup_created_at":point["created_at"],
                        "manifest_sha256":hashlib.sha256(manifest.read_bytes()).hexdigest(),
                        "database_count":archive["database_count"],"table_count":archive["table_count"],
                        "record_count":archive["record_count"],"cases":archive["cases"],
                        "exact_rows_verified":True,"financial_cents_match":archive["financial_cents_match"],
                        "native_domains":domains,"native_read_verification":reads,
                        "source_unchanged":True,"source_write_frozen":False,
                        "external_attachments_verified":False,"application_ready":False}
                with pg.transaction() as tx:
                    tx.execute("CREATE TABLE public.kurtex_candidate_evidence (id integer PRIMARY KEY CHECK(id=1), report jsonb NOT NULL)")
                    tx.execute("INSERT INTO public.kurtex_candidate_evidence VALUES(1,%s::jsonb)",(json.dumps(report),))
                    tx.execute("REVOKE ALL ON TABLE public.kurtex_candidate_evidence FROM PUBLIC")
            return dict(report,retained_read_only=True)
    finally:
        store.close()


def main():
    if os.environ.get("KURTEX_RUNTIME")!="native-candidate" or any(os.environ.get(k) for k in ("BOT_TOKEN","DATABASE_URL","KURTEX_DATABASE_URL")):
        raise RuntimeError("Dedicated private candidate importer required")
    state={"status":"running"}
    def job():
        try:
            report=run()
            print("[NATIVE CANDIDATE] "+json.dumps(report,sort_keys=True),flush=True)
            state["status"]="verified"
        except Exception as exc:
            frames=[{"file":Path(frame.filename).name,"line":frame.lineno,"function":frame.name} for frame in traceback.extract_tb(exc.__traceback__)]
            print("[NATIVE CANDIDATE] FAILED "+json.dumps({"type":type(exc).__name__,"sqlstate":getattr(exc,"sqlstate",None),"frames":frames,"syntax_file":Path(exc.filename).name if isinstance(exc,SyntaxError) and exc.filename else None,"syntax_line":getattr(exc,"lineno",None)},sort_keys=True),flush=True)
            state["status"]="failed"
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health/live","/health/ready"):
                self.send_error(404);return
            ok=self.path=="/health/live" or state["status"]=="verified"
            self.send_response(200 if ok else 503);self.end_headers()
            self.wfile.write(state["status"].encode())
        def log_message(self,*_):
            pass
    threading.Thread(target=job,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","8080"))),Handler).serve_forever()

if __name__=="__main__":
    main()
