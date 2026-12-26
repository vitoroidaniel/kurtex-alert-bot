"""Private recovery verifier. Only reads backup objects and temporary local copies."""
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import threading
import time

from backend.storage.backup_ops import client, read_manifest, download, PREFIX
from backend.storage.migration_inventory import inventory


def latest_point(store, bucket):
    newest = None
    for page in store.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="sqlite/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith("/manifest.json"):
                continue
            prefix = key[:-len("manifest.json")]
            if PREFIX.fullmatch(prefix) and (newest is None or prefix > newest):
                newest = prefix
    if newest is None:
        raise RuntimeError("No backup manifest available")
    return read_manifest(store, bucket, newest)


def verify_latest():
    store, bucket = client()
    try:
        point = latest_point(store, bucket)
        with tempfile.TemporaryDirectory(prefix="kurtex-recovery-") as tmp:
            root = Path(tmp)
            for item in point["files"]:
                download(store, bucket, item, root / item["name"])
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps(point), encoding="utf-8")
            report = inventory(root, manifest)
            # Compare only aggregate metadata, never log record values.
            with closing(sqlite3.connect((root / "kurtex.sqlite3").resolve().as_uri() +
                                         "?mode=ro&immutable=1", uri=True)) as conn:
                from backend.ai.fleet_expenses import case_total_cents
                counts, cents = 0, 0
                for case_id, raw in conn.execute("SELECT id,data_json FROM cases"):
                    case = json.loads(raw)
                    if str(case.get("id")) != str(case_id):
                        raise ValueError("Case identity mismatch")
                    counts += 1
                    cents += case_total_cents(case)
            return {"backup_created_at": point["created_at"], "databases": [
                    {"name": d["name"], "tables": len(d["tables"]), "bytes": d["bytes"]}
                    for d in report["databases"]], "cases": counts,
                    "financial_records_read": True, "financial_total_cents": cents,
                    "foreign_key_violations": report["foreign_key_violations"],
                    "verified_at": datetime.now(timezone.utc).isoformat(),
                    "scope": "restored SQLite copies; not PostgreSQL reconciliation"}
    finally:
        store.close()


def main():
    if os.environ.get("KURTEX_RUNTIME") != "recovery-verify":
        raise RuntimeError("Explicit recovery runtime required")
    if os.environ.get("BOT_TOKEN") or os.environ.get("DATABASE_URL") or os.environ.get("KURTEX_DATABASE_URL"):
        raise RuntimeError("Recovery verifier must not receive bot or application database credentials")
    state = {"status": "starting"}
    lock = threading.Lock()

    def verify_loop():
        while True:
            try:
                result = verify_latest()
                with lock:
                    state.update(status="verified", checked_at=time.time())
                # Keep financial figures and record values out of shared logs.
                result.pop("financial_total_cents", None)
                print("[RECOVERY] " + json.dumps(result, sort_keys=True), flush=True)
            except Exception as exc:
                with lock:
                    state.update(status="failed")
                print("[RECOVERY] FAILED " + type(exc).__name__, flush=True)
            time.sleep(86400 if state["status"] == "verified" else 300)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health/live", "/health/ready"):
                self.send_error(404)
                return
            with lock:
                ready = state["status"] == "verified" and time.time() - state.get("checked_at", 0) < 90000
            ok = self.path == "/health/live" or ready
            self.send_response(200 if ok else 503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": ok, "role": "recovery-verifier"}).encode())

        def log_message(self, *_):
            pass

    threading.Thread(target=verify_loop, daemon=True, name="backup-verification").start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()


if __name__ == "__main__":
    main()
