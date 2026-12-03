"""Rehearse PostgreSQL recovery inside an isolated staging cron container."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile

from psycopg.conninfo import conninfo_to_dict

from backend.storage.object_rehearsal import client, fingerprint
from scripts.phase1_backup import digest
from scripts.postgres_backup_verify import create, restore

PROJECT = "b34e4565-81c2-4626-acd4-8437ef1dc77f"
ENVIRONMENT = "2af7bf16-bac3-463f-a080-1fbd2148ee22"
RESTORE_URL = "postgresql://postgres@127.0.0.1:55432/kurtex_restore_staging"


def source():
    if (os.getenv("RAILWAY_PROJECT_ID"), os.getenv("RAILWAY_ENVIRONMENT_ID")) != (PROJECT, ENVIRONMENT):
        raise RuntimeError("Kurtex staging is required")
    dsn = os.environ["KURTEX_BACKUP_SOURCE_DSN"]
    options = conninfo_to_dict(dsn)
    if (options.get("host") != "postgres.railway.internal"
            or "hostaddr" in options or "service" in options):
        raise ValueError("The staging private PostgreSQL endpoint is required")
    return dsn


def command(*args):
    result = subprocess.run(
        args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False, timeout=300,
    )
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed with exit code {result.returncode}")


def upload_encrypted(bundle, directory, recipient):
    if not re.fullmatch(r"age1[0-9a-z]{58}", recipient):
        raise ValueError("A valid age public recipient is required")
    encrypted = directory / "database.tar.gz.age"
    with subprocess.Popen(
        ["age", "--encrypt", "--recipient", recipient, "--output", str(encrypted)],
        stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as encrypt:
        with tarfile.open(fileobj=encrypt.stdin, mode="w|gz") as archive:
            for name in ("database.dump", "manifest.json"):
                archive.add(bundle / name, arcname=name, recursive=False)
        encrypt.stdin.close()
        if encrypt.wait(timeout=30):
            raise RuntimeError("Backup encryption failed")
    expected = digest(encrypted)
    key = "backups/staging/postgres/" + directory.name + "/" + expected["sha256"] + ".tar.gz.age"
    s3, bucket = client()
    with encrypted.open("rb") as stream:
        s3.upload_fileobj(stream, bucket, key, ExtraArgs={"ContentType": "application/octet-stream"})
    response = s3.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    try:
        sha, size = fingerprint(body)
    finally:
        body.close()
    if {"sha256": sha, "bytes": size} != expected:
        raise RuntimeError("Encrypted backup read-back mismatch")
    return {"object_key": key, **expected}


def run(mode):
    dsn = source()
    recipient = os.environ["KURTEX_BACKUP_AGE_RECIPIENT"] if mode == "archive" else None
    # Do not let an inherited PostgreSQL destination redirect local tools.
    for key in ("PGHOST", "PGHOSTADDR", "PGPORT", "PGSERVICE", "PGDATABASE", "PGUSER"):
        os.environ.pop(key, None)
    with tempfile.TemporaryDirectory(prefix="kurtex-restore-") as tmp:
        root = Path(tmp)
        cluster = root / "cluster"
        bundle = root / "bundle"
        create(dsn, bundle)
        command("initdb", "-D", str(cluster), "-U", "postgres",
                "--auth=trust", "--no-locale", "--encoding=UTF8")
        command("pg_ctl", "-D", str(cluster), "-l", str(root / "postgres.log"),
                "-o", "-h 127.0.0.1 -p 55432 -k ''", "-w", "start")
        try:
            command("createdb", "-h", "127.0.0.1", "-p", "55432",
                    "-U", "postgres", "kurtex_restore_staging")
            report = restore(bundle, RESTORE_URL)
        finally:
            command("pg_ctl", "-D", str(cluster), "-w", "-m", "fast", "stop")
        if recipient is not None:
            report["archive"] = upload_encrypted(bundle, root, recipient)
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("rehearse", "archive"))
    try:
        print(json.dumps(run(parser.parse_args().mode)), flush=True)
    except Exception as exc:
        print(json.dumps({"verified": False, "error_type": type(exc).__name__}), flush=True)
        raise SystemExit(1) from None
