"""Create and verify a private PostgreSQL backup using an isolated restore database."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from psycopg import connect, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from scripts.phase1_backup import digest


def inventory(conn):
    """Fingerprint each table's row multiset without retaining its contents."""
    conn.execute("SET LOCAL TIME ZONE 'UTC'")
    conn.execute("SET LOCAL DateStyle TO 'ISO, YMD'")
    conn.execute("SET LOCAL search_path TO pg_catalog")
    tables = conn.execute("""
        SELECT n.nspname, c.relname FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r' AND n.nspname !~ '^pg_'
          AND n.nspname <> 'information_schema'
        ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C"
    """).fetchall()
    result = []
    for schema, table in tables:
        sha = hashlib.sha256()
        count = 0
        with conn.cursor(name="backup_inventory") as rows:
            rows.execute(sql.SQL(
                """SELECT encode(sha256(convert_to(to_jsonb(t)::text, 'UTF8')), 'hex')
                   FROM ONLY {} t ORDER BY 1"""
            ).format(sql.Identifier(schema, table)))
            for (row_hash,) in rows:
                sha.update(row_hash.encode("ascii"))
                count += 1
        result.append({"schema": schema, "table": table, "rows": count, "row_hashes": sha.hexdigest()})
    return result


def run_postgres(program, dsn, *args):
    options = conninfo_to_dict(dsn)
    password = options.pop("password", None)
    environment = os.environ.copy()
    for key in ("KURTEX_BACKUP_SOURCE_DSN", "KURTEX_BACKUP_RESTORE_DSN", "PGPASSWORD"):
        environment.pop(key, None)
    if password is not None:
        environment["PGPASSWORD"] = password
    result = subprocess.run(
        [program, "--no-password", "--dbname", make_conninfo(**options), *args],
        env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False, timeout=3600,
    )
    if result.returncode:
        raise RuntimeError(f"{program} failed with exit code {result.returncode}")


def create(source_dsn, destination):
    destination = Path(destination)
    destination.mkdir(mode=0o700, exist_ok=False)
    # The manifest is published only after the archive and row inventory complete.
    with tempfile.TemporaryDirectory(dir=destination) as workspace:
        archive = Path(workspace) / "database.dump"
        with connect(source_dsn, connect_timeout=10) as source:
            source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = source.execute("SELECT pg_export_snapshot()").fetchone()[0]
            created = datetime.now(timezone.utc).isoformat()
            run_postgres("pg_dump", source_dsn, "--format=custom", "--snapshot", snapshot,
                         "--file", str(archive))
            tables = inventory(source)
        if not tables:
            raise RuntimeError("Source database has no application tables")
        manifest = {"version": 1, "created_at": created, "archive": digest(archive), "tables": tables}
        manifest_file = Path(workspace) / "manifest.json"
        manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        archive.chmod(0o600)
        manifest_file.chmod(0o600)
        archive.rename(destination / archive.name)
        manifest_file.rename(destination / manifest_file.name)
    return {"tables": len(tables), "rows": sum(table["rows"] for table in tables)}


def restore(bundle, destination_dsn):
    options = conninfo_to_dict(destination_dsn)
    if (options.get("host") not in ("localhost", "127.0.0.1", "::1")
            or options.get("hostaddr") not in (None, "127.0.0.1", "::1")
            or "service" in options
            or not re.fullmatch(r"kurtex_restore_[a-z0-9_]{1,40}", options.get("dbname", ""))):
        raise ValueError("Restore requires a dedicated localhost kurtex_restore_* database")
    options.setdefault("hostaddr", "::1" if options["host"] == "::1" else "127.0.0.1")
    destination_dsn = make_conninfo(**options)
    bundle = Path(bundle)
    archive = bundle / "database.dump"
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("version") != 1 or digest(archive) != manifest.get("archive"):
        raise RuntimeError("Backup archive does not match the trusted manifest")
    with connect(destination_dsn, connect_timeout=10) as target:
        if target.execute("""
            SELECT EXISTS (
                SELECT 1 FROM pg_namespace WHERE nspname !~ '^pg_'
                  AND nspname NOT IN ('public', 'information_schema')
                UNION ALL
                SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace
                UNION ALL
                SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace
                UNION ALL
                SELECT 1 FROM pg_type WHERE typnamespace = 'public'::regnamespace
            )
        """).fetchone()[0]:
            raise RuntimeError("Restore database is not empty")
        run_postgres("pg_restore", destination_dsn, "--single-transaction", "--exit-on-error",
                     "--no-owner", "--no-privileges", str(archive))
    with connect(destination_dsn, connect_timeout=10) as target:
        target.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        tables = inventory(target)
    if tables != manifest.get("tables"):
        raise RuntimeError("Restored tables do not match the source inventory")
    return {"verified": True, "tables": len(tables), "rows": sum(table["rows"] for table in tables)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("create", "restore"))
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "create":
            report = create(os.environ["KURTEX_BACKUP_SOURCE_DSN"], args.bundle)
        else:
            report = restore(args.bundle, os.environ["KURTEX_BACKUP_RESTORE_DSN"])
        print(json.dumps(report))
    except Exception as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
