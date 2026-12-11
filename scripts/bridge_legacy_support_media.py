#!/usr/bin/env python3
"""One-shot operator bridge for immutable legacy support originals.

Run inside the existing legacy bot container via an authenticated operator shell.
No deployment, database migration, polling, source writes or deletions.
Default dry run. This is not the final frozen snapshot reconciliation.
"""
import argparse
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
import stat
from contextlib import closing

KEY=re.compile(r"[0-9a-f]{40}\.(?:png|jpg|webp|pdf)")
LIMIT=10*1024*1024

def references(root):
    path=root/"kurtex.sqlite3"
    if not path.is_file():raise RuntimeError("Legacy database not mounted")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        refs=set()
        for table,col in (("bot_feedback_messages","local_file_key"),("feedback_private_notes","file_key")):
            for (key,) in db.execute(f"SELECT {col} FROM {table} WHERE coalesce({col},'')<>''"):
                if not isinstance(key,str) or not KEY.fullmatch(key):raise RuntimeError("Unsupported legacy support key")
                refs.add(key)
        db.rollback()
    if len(refs)>500:raise RuntimeError("Unexpected source size; review before running")
    return refs

def original(root,key):
    if not KEY.fullmatch(key):raise ValueError("Invalid key")
    folder=root/"feedback_uploads"
    if folder.is_symlink() or not folder.is_dir():raise FileNotFoundError("Original directory unavailable")
    fd=os.open(folder/key,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        a=os.fstat(stream.fileno())
        if not stat.S_ISREG(a.st_mode) or not 0<a.st_size<=LIMIT:raise ValueError("Invalid original size/type")
        raw=stream.read(LIMIT+1)
        b=os.fstat(stream.fileno())
        if (a.st_size,a.st_mtime_ns,a.st_ino)!=(b.st_size,b.st_mtime_ns,b.st_ino) or len(raw)!=a.st_size:raise ValueError("Original changed")
    return raw

def read(store,bucket,key):
    try:obj=store.get_object(Bucket=bucket,Key=key)
    except Exception as exc:
        if getattr(exc,"response",{}).get("Error",{}).get("Code") in ("NoSuchKey","404","NotFound"):return None
        raise
    with closing(obj["Body"]) as body:
        if not 0<obj.get("ContentLength",0)<=LIMIT:raise ValueError("Unexpected destination size")
        raw=body.read(LIMIT+1)
        if len(raw)!=obj["ContentLength"] or obj.get("Metadata",{}).get("sha256")!=hashlib.sha256(raw).hexdigest():raise ValueError("Destination checksum missing or invalid")
        return raw

def bridge(root,refs,store,bucket,apply=False):
    result={"referenced":len(refs),"existing_verified":0,"would_copy":0,"copied_verified":0,"source_invalid":0,"destination_conflict_or_error":0}
    ledger=hashlib.sha256()
    for ident in sorted(refs):
        try:raw=original(root,ident)
        except (OSError,ValueError):
            result["source_invalid"]+=1;continue
        sha=hashlib.sha256(raw).hexdigest();key="support/v1/"+ident
        try:
            dest=read(store,bucket,key)
            if dest is not None:
                if dest!=raw:raise ValueError("Existing destination differs")
                result["existing_verified"]+=1
            elif not apply:
                result["would_copy"]+=1;continue
            else:
                # Check source again before a conditional destination creation.
                if original(root,ident)!=raw:raise ValueError("Source changed")
                store.put_object(Bucket=bucket,Key=key,Body=raw,ContentType=mimetypes.guess_type(ident)[0] or "application/octet-stream",Metadata={"sha256":sha},IfNoneMatch="*")
                if read(store,bucket,key)!=raw:raise ValueError("Destination readback mismatch")
                result["copied_verified"]+=1
            ledger.update((ident+":"+sha+"\n").encode())
        except Exception:result["destination_conflict_or_error"]+=1
    return {"counts":result,"applied":apply,"ledger_sha256":ledger.hexdigest(),
            "passed":not any(result[k] for k in ("source_invalid","destination_conflict_or_error","would_copy")),
            "external_attachments_verified":False,"scope":"current live legacy support originals only; repeat at final freeze"}

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--apply",action="store_true");a=p.parse_args()
    if os.getenv("RAILWAY_SERVICE_NAME")!="kurtex-alert-bot":raise RuntimeError("Run only in the authorized legacy bot service")
    if os.getenv("KURTEX_S3_ENABLED")!="1":raise RuntimeError("Object storage is not enabled")
    root=Path("/app/data")
    import boto3
    from botocore.config import Config
    store=boto3.client("s3",endpoint_url=os.environ["KURTEX_S3_ENDPOINT"],
        region_name=os.getenv("KURTEX_S3_REGION","auto"),aws_access_key_id=os.environ["KURTEX_S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["KURTEX_S3_SECRET_KEY"],
        config=Config(signature_version="s3v4",connect_timeout=5,read_timeout=20,retries={"max_attempts":2},
            s3={"addressing_style":os.getenv("KURTEX_S3_ADDRESSING","virtual")}))
    try:
        refs=references(root)
        result=bridge(root,refs,store,os.environ["KURTEX_S3_BUCKET"],a.apply)
        result["reference_inventory_unchanged"]=refs==references(root)
        if not result["reference_inventory_unchanged"]:result["passed"]=False
        print("[LEGACY SUPPORT BRIDGE] "+json.dumps(result,sort_keys=True),flush=True)
        if not result["passed"]:raise SystemExit(1)
    finally:store.close()
if __name__=="__main__":main()
