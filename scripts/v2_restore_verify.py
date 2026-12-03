"""Verify and rehearse restoring a SQLite backup, never overwriting live storage.

The output contains counts and digests only, not operational data.
Use: python -m scripts.v2_restore_verify BACKUP NEW_RESTORE_PATH
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from scripts.backup_sqlite import snapshot

def report(path):
    path=Path(path).resolve(strict=True)
    digest=hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(256*1024), b""):
            digest.update(chunk)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
            raise RuntimeError("Database integrity verification failed")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Database foreign key verification failed")
        tables=[r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts={}
        fingerprints={}
        for table in tables:
            quoted='"'+table.replace('"','""')+'"'
            count=total=xor=0
            def encode(value):
                if isinstance(value,bytes):
                    return {"bytes_hex":value.hex()}
                raise TypeError("Unsupported database type")
            for row in conn.execute("SELECT * FROM "+quoted):
                number=int.from_bytes(hashlib.sha256(json.dumps(row,ensure_ascii=False,separators=(",",":"),default=encode).encode()).digest(),"big")
                count+=1
                total=(total+number)%(1<<256)
                xor^=number
            counts[table]=count
            fingerprints[table]=[f"{total:064x}",f"{xor:064x}"]
        return {"sha256":digest.hexdigest(),"bytes":path.stat().st_size,"counts":counts,"row_fingerprints":fingerprints}

def rehearse(source,destination):
    source,destination=Path(source).resolve(strict=True),Path(destination).resolve()
    if destination.name=="kurtex.sqlite3" or Path("/app/data") in destination.parents:
        raise ValueError("Restore only to a new offline rehearsal file.")
    before=report(source)
    snapshot(source,destination)
    after=report(destination)
    if before["counts"]!=after["counts"] or before["row_fingerprints"]!=after["row_fingerprints"]:
        raise RuntimeError("Restore reconciliation failed")
    return {"verified":True,"source":before,"restored":after,
            "scope":"SQLite database only. External files, other stores, secrets and PostgreSQL require separate recovery checks."}

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup")
    parser.add_argument("restore")
    args=parser.parse_args()
    try:
        print(json.dumps(rehearse(args.backup,args.restore),indent=2))
    except Exception as exc:
        print(json.dumps({"verified":False,"error_type":type(exc).__name__}))
        raise SystemExit(1) from None
