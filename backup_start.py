"""Verified SQLite backups; execute before importing the application."""
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import threading
import time
import uuid

DATA = Path(os.environ.get("KURTEX_BACKUP_DATA_DIR", "/app/data"))

def snapshot(source, target):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst, pages=256, sleep=0.1)
            dst.execute("PRAGMA journal_mode=DELETE")
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("SQLite integrity check failed: " + source.name)

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def offsite_target():
    """Optional independently hosted, private S3-compatible backup destination."""
    if os.environ.get("KURTEX_OFFSITE_ENABLED") != "1":
        return None
    from urllib.parse import urlparse
    import boto3
    from botocore.config import Config
    endpoint = os.environ["KURTEX_OFFSITE_ENDPOINT"]
    if urlparse(endpoint).scheme != "https" or not urlparse(endpoint).hostname:
        raise RuntimeError("Offsite storage must use HTTPS")
    if urlparse(endpoint).hostname == urlparse(os.environ["KURTEX_BACKUP_ENDPOINT"]).hostname:
        raise RuntimeError("Offsite storage must use an independent endpoint")
    store = boto3.client("s3",endpoint_url=endpoint,
        aws_access_key_id=os.environ["KURTEX_OFFSITE_ACCESS_KEY"],
        aws_secret_access_key=os.environ["KURTEX_OFFSITE_SECRET_KEY"],
        region_name=os.environ.get("KURTEX_OFFSITE_REGION","auto"),
        config=Config(signature_version="s3v4",s3={"addressing_style":os.environ.get("KURTEX_OFFSITE_ADDRESSING","virtual")},
                      connect_timeout=10,read_timeout=60,retries={"max_attempts":3}))
    return store,os.environ["KURTEX_OFFSITE_BUCKET"]

def upload_verified(store,bucket,key,target,checksum,size):
    with target.open("rb") as stream:
        store.put_object(Bucket=bucket, Key=key, Body=stream, Metadata={"sha256": checksum})
    h = hashlib.sha256()
    count = 0
    with closing(store.get_object(Bucket=bucket, Key=key)["Body"]) as body:
        for chunk in iter(lambda:body.read(1024*1024),b""):
            h.update(chunk)
            count += len(chunk)
    if count != size or h.hexdigest() != checksum:
        raise RuntimeError("Remote backup verification failed: "+target.name)

def backup(reason):
    import boto3
    from botocore.config import Config
    files = sorted(DATA.glob("*.sqlite3"))
    if not (DATA / "kurtex.sqlite3").is_file():
        raise RuntimeError("Production database not found; refusing to start")
    s3 = boto3.client("s3", endpoint_url=os.environ["KURTEX_BACKUP_ENDPOINT"],
        aws_access_key_id=os.environ["KURTEX_BACKUP_ACCESS_KEY"],
        aws_secret_access_key=os.environ["KURTEX_BACKUP_SECRET_KEY"],
        region_name=os.environ.get("KURTEX_BACKUP_REGION", "auto"),
        config=Config(signature_version="s3v4", s3={"addressing_style": os.environ.get("KURTEX_BACKUP_ADDRESSING", "virtual")},
                      connect_timeout=10, read_timeout=60, retries={"max_attempts": 3}))
    bucket = os.environ["KURTEX_BACKUP_BUCKET"]
    # Keep the working primary backup independent of offsite availability.
    targets = [(s3,bucket)]
    now = dt.datetime.now(dt.timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    prefix = "sqlite/" + stamp + "-" + reason + "-" + uuid.uuid4().hex[:12] + "/"
    manifest = {"created_at": now.isoformat(), "reason": reason, "deployment": os.environ.get("RAILWAY_DEPLOYMENT_ID", ""), "commit": os.environ.get("RAILWAY_GIT_COMMIT_SHA", ""), "files": []}
    with tempfile.TemporaryDirectory(prefix="kurtex-backup-") as directory:
        for source in files:
            target = Path(directory) / source.name
            snapshot(source, target)
            checksum = digest(target)
            size = target.stat().st_size
            key = prefix + source.name
            for store,name in targets:
                upload_verified(store,name,key,target,checksum,size)
            manifest["files"].append({"name": source.name, "key": key, "size": size, "sha256": checksum})
    manifest["offsite_verified"] = False
    for store,name in reversed(targets):
        store.put_object(Bucket=name, Key=prefix+"manifest.json", Body=json.dumps(manifest).encode(), ContentType="application/json")
    print("[DATABASE BACKUP] VERIFIED", prefix, len(files), "databases", flush=True)
    return prefix

def periodic():
    while True:
        time.sleep(3600)
        try:
            from backend.storage.backup_ops import run_backup
            prefix=run_backup("hourly", prune=True)
            if os.environ.get("KURTEX_OFFSITE_ENABLED") == "1":
                from backend.storage import offsite_backup
                from backend.storage.backup_ops import notify_failure
                try:
                    result=offsite_backup.run(DATA,prefix)
                    offsite_backup.persist_status(DATA,dict(result,state="verified"))
                    print("[OFFSITE BACKUP] VERIFIED",prefix,flush=True)
                except Exception as exc:
                    offsite_backup.persist_status(DATA,{"state":"failed","error":type(exc).__name__})
                    notify_failure("offsite backup",type(exc).__name__)
                    print("[OFFSITE BACKUP] FAILED",type(exc).__name__,flush=True)
        except Exception as exc:
            print("[DATABASE BACKUP] FAILED:", type(exc).__name__, flush=True)

def main():
    from backend.infrastructure.maintenance import active,serve_frozen
    if active():
        serve_frozen(DATA)
        return
    from backend.storage.runtime_engine import require_supported_storage
    require_supported_storage()
    if os.environ.get("KURTEX_BACKUP_REQUIRED") == "1":
        from backend.storage.backup_ops import run_backup, install_audit
        from backend.core import ops_metrics
        try:
            prefix=run_backup("pre-start")
            ops_metrics.release_record(DATA,"backup verified",{"prefix":prefix})
        except Exception as exc:
            ops_metrics.release_record(DATA,"backup failed",{"error":type(exc).__name__})
            raise
        from backend.storage import migration_guard, db
        from backend.storage.backup_ops import notify_failure, set_status
        try:
            result=migration_guard.rehearsal(DATA)
            ops_metrics.release_record(DATA,"rehearsal passed",result)
            conn, _ = db._ensure_ready(DATA, force_migrations=True)
            conn.close()
            install_audit()
            ops_metrics.release_record(DATA,"migration passed",result)
            print("[MIGRATION SAFETY] PRODUCTION PASSED", flush=True)
        except Exception as exc:
            ops_metrics.release_record(DATA,"migration failed",{"error":type(exc).__name__})
            set_status("failed", "migration", type(exc).__name__)
            notify_failure("migration", type(exc).__name__)
            raise
        threading.Thread(target=periodic, daemon=True, name="database-backup").start()
    elif os.environ.get("RAILWAY_ENVIRONMENT_NAME", "").lower() == "production":
        raise RuntimeError("Production backups must be enabled")
    runpy.run_path("bot.py", run_name="__main__")

if __name__ == "__main__":
    main()
