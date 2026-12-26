"""Read-only checksum verification of original case attachment objects.

Uses a verified production backup for expected identities and the historical
attachment migration ledger for independently recorded SHA-256 checksums.
Never creates, repairs, deletes, or modifies objects.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading

from backend.infrastructure.recovery_runtime import latest_point
from backend.storage.backup_ops import client, download, read_manifest, PREFIX
from backend.storage import attachment_bucket as objects


def case_snapshots(conn):
    yield from conn.execute("SELECT id,data_json FROM cases")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='case_recycle_bin'").fetchone():
        for case_id,raw,digest in conn.execute("SELECT case_id,snapshot_json,sha256 FROM case_recycle_bin"):
            if hashlib.sha256(raw.encode("utf-8")).hexdigest()!=digest:
                raise ValueError("Archived case checksum mismatch")
            yield case_id,raw


def expected_objects(root):
    expected={}
    with closing(sqlite3.connect((root/"kurtex.sqlite3").resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as conn:
        for case_id,raw in case_snapshots(conn):
            case=json.loads(raw)
            if not isinstance(case,dict) or str(case.get("id"))!=str(case_id):
                raise ValueError("Case identity mismatch")
            for item in case.get("workspace_attachments") or []:
                if not isinstance(item,dict):
                    raise ValueError("Invalid attachment reference")
                for entry in (item,*(item.get("versions") or [])):
                    if not isinstance(entry,dict):
                        raise ValueError("Invalid attachment version")
                    blob=str(entry.get("blob_id") or entry.get("id") or "")
                    extension=str(entry.get("extension") or item.get("extension") or "")
                    key=objects.key(str(case_id),blob+extension)
                    size=int(entry.get("size") or 0)
                    if size<=0:
                        raise ValueError("Missing or invalid attachment size")
                    if key in expected and expected[key]!=size:
                        raise ValueError("Conflicting attachment sizes")
                    expected[key]=size
    with closing(sqlite3.connect((root/"attachment_bucket_migration.sqlite3").resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as conn:
        ledger={key:(size,sha) for key,size,sha in conn.execute("SELECT object_key,size,sha256 FROM verified")}
    return expected,ledger


def verify_one(entry):
    key,size,receipt=entry
    try:
        response=objects.client().get_object(Bucket=objects.bucket(),Key=key)
        sha=hashlib.sha256();length=0
        with closing(response["Body"]) as body:
            for chunk in body.iter_chunks(1024*1024):
                length+=len(chunk)
                if length>size:
                    return "size_mismatch"
                sha.update(chunk)
        if length!=size:
            return "size_mismatch"
        actual=sha.hexdigest()
        metadata=response.get("Metadata",{}).get("sha256")
        if metadata and metadata!=actual:
            return "checksum_mismatch"
        if not receipt:
            return "size_only" if not metadata else "object_metadata_only"
        if receipt!=(size,actual):
            return "checksum_mismatch"
        return "verified"
    except Exception as exc:
        from botocore.exceptions import ClientError
        if isinstance(exc,ClientError) and exc.response.get("Error",{}).get("Code") in ("NoSuchKey","404","NotFound"):
            return "missing"
        return "read_error"


def pinned_point(store,bucket):
    expected=os.environ.get("KURTEX_VERIFY_MANIFEST_SHA256","")
    if not expected:
        return latest_point(store,bucket)
    if len(expected)!=64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("Invalid recovery manifest digest")
    # Restrict listing to the candidate's backup date, never verify a different snapshot.
    date=os.environ["KURTEX_VERIFY_BACKUP_DATE"]
    if len(date)!=8 or not date.isascii() or not date.isdecimal():
        raise ValueError("Invalid recovery backup date")
    for page in store.get_paginator("list_objects_v2").paginate(Bucket=bucket,Prefix="sqlite/"+date):
        for item in page.get("Contents",[]):
            key=item["Key"]
            if not key.endswith("/manifest.json"):
                continue
            prefix=key[:-len("manifest.json")]
            if not PREFIX.fullmatch(prefix):
                continue
            point=read_manifest(store,bucket,prefix)
            if hashlib.sha256(json.dumps(point,sort_keys=True).encode("utf-8")).hexdigest()==expected:
                return point
    raise ValueError("Candidate recovery manifest not found")


def run():
    store,bucket=client()
    try:
        point=pinned_point(store,bucket)
        with tempfile.TemporaryDirectory(prefix="kurtex-file-verification-") as tmp:
            root=Path(tmp)
            names={"kurtex.sqlite3","attachment_bucket_migration.sqlite3"}
            for item in point["files"]:
                if item["name"] in names:
                    download(store,bucket,item,root/item["name"])
            expected,ledger=expected_objects(root)
            totals={}
            with ThreadPoolExecutor(max_workers=4) as pool:
                for result in pool.map(verify_one,[(key,size,ledger.get(key)) for key,size in expected.items()]):
                    totals[result]=totals.get(result,0)+1
                    if sum(totals.values())%50==0:
                        print("[ATTACHMENT PROGRESS] "+str(sum(totals.values())),flush=True)
            return {"backup_created_at":point["created_at"],"manifest_sha256":hashlib.sha256(json.dumps(point,sort_keys=True).encode("utf-8")).hexdigest(),"referenced_originals":len(expected),
                    "historical_checksum_receipts":len(ledger),"results":totals,
                    "unreferenced_receipts":len(ledger.keys()-expected.keys()),
                    "references_without_receipts":len(expected.keys()-ledger.keys()),
                    "all_originals_verified":totals.get("verified",0)==len(expected),
                    "scope":"active and recycled workspace originals and historical versions; excludes Telegram and other media"}
    finally:
        store.close()


def main():
    if os.environ.get("KURTEX_RUNTIME")!="attachment-rehearsal" or os.environ.get("BOT_TOKEN") or os.environ.get("DATABASE_URL"):
        raise RuntimeError("Dedicated read-only attachment verifier required")
    state={"finished":False}
    def job():
        try:
            print("[ATTACHMENT REHEARSAL] "+json.dumps(run(),sort_keys=True),flush=True)
        except Exception as exc:
            print("[ATTACHMENT REHEARSAL] FAILED "+type(exc).__name__,flush=True)
        finally:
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
