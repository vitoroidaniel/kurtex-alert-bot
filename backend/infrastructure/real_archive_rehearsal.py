"""Real-data, lossless PostgreSQL archival rehearsal in a newly created database.

This is not an application migration. Every SQLite table is copied as typed
records, including security metadata and BLOB bytes, into a private, temporary
database. No application tables or source snapshots are changed. The temporary
database is dropped after verification. No business record values are logged.
"""
import base64
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import uuid
from urllib.parse import urlsplit

from backend.infrastructure.recovery_runtime import latest_point
from backend.storage.backup_ops import client, download
from backend.storage.migration_inventory import inventory, identifier
from backend.ai.fleet_expenses import case_total_cents


def encoded_row(row):
    def encode(value):
        if value is None:
            return ["null", None]
        if isinstance(value, int):
            return ["integer", str(value)]
        if isinstance(value, float):
            return ["real", value.hex()]
        if isinstance(value, bytes):
            return ["blob", base64.b64encode(value).decode("ascii")]
        if isinstance(value, str):
            return ["text", value]
        raise ValueError("Unsupported SQLite value")
    return json.dumps([encode(v) for v in row], ensure_ascii=True,
                      separators=(",", ":"), allow_nan=False).encode("ascii")


@contextmanager
def isolated_database(url, *, retain_verified=False):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    parsed = urlsplit(url)
    if parsed.scheme not in ("postgres", "postgresql") or not parsed.hostname or not parsed.hostname.endswith(".railway.internal"):
        raise ValueError("Private Railway database URL required")
    options = conninfo_to_dict(url)
    if any(k in options for k in ("hostaddr", "service", "options")):
        raise ValueError("Unexpected connection overrides")
    name = "kurtex_rehearsal_" + uuid.uuid4().hex
    created = False
    retained = False
    with psycopg.connect(url, autocommit=True, connect_timeout=10) as admin:
        try:
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
            created = True
            admin.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))
            options["dbname"] = name
            with psycopg.connect(make_conninfo(**options), connect_timeout=10) as target:
                if target.execute("SELECT current_database()").fetchone()[0] != name:
                    raise RuntimeError("Isolated database identity mismatch")
                yield target
            if retain_verified:
                # A successful candidate stays private and read-only by default.
                # It is not the current application database and is not routed.
                admin.execute(sql.SQL("ALTER DATABASE {} SET default_transaction_read_only TO on").format(sql.Identifier(name)))
                retained = True
        finally:
            if created and not retained:
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def transfer(root, report, target):
    target.execute("CREATE TABLE snapshot_tables (source_db text NOT NULL, source_table text NOT NULL, schema_json text NOT NULL, row_count bigint NOT NULL, sha256 text NOT NULL, PRIMARY KEY(source_db,source_table))")
    target.execute("CREATE TABLE snapshot_rows (source_db text NOT NULL, source_table text NOT NULL, ordinal bigint NOT NULL, data bytea NOT NULL, PRIMARY KEY(source_db,source_table,ordinal))")
    results, case_count, case_cents = [], 0, 0
    for database in report["databases"]:
        path = root / database["name"]
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)) as source:
            source.execute("PRAGMA query_only=ON")
            source.execute("PRAGMA trusted_schema=OFF")
            tables = source.execute("SELECT name,type FROM sqlite_master WHERE type IN ('table','view') ORDER BY name").fetchall()
            known = {t["name"]:t for t in database["tables"]}
            for name, kind in tables:
                if kind == "view":
                    continue
                # Includes sqlite_sequence; unknown tables are archived rather
                # than silently discarded. Views and DDL are in schema metadata.
                if name != "sqlite_sequence" and name.startswith("sqlite_"):
                    continue
                cols = [r[1] for r in source.execute("SELECT * FROM pragma_table_xinfo(?)", (name,)) if r[6] != 1]
                if not cols:
                    raise ValueError("Table without readable columns")
                query = "SELECT " + ",".join(identifier(c) for c in cols) + " FROM " + identifier(name)
                expected = hashlib.sha256()
                n = 0
                rows = source.execute(query)
                with target.cursor() as cur:
                    while batch := rows.fetchmany(100):
                        values = []
                        for row in batch:
                            raw = encoded_row(row)
                            expected.update(len(raw).to_bytes(8,"big"))
                            expected.update(raw)
                            values.append((database["name"],name,n,raw))
                            n += 1
                            if database["name"] == "kurtex.sqlite3" and name == "cases":
                                case = json.loads(row[cols.index("data_json")])
                                if str(case["id"]) != str(row[cols.index("id")]):
                                    raise ValueError("Case ID mismatch")
                                case_count += 1
                                case_cents += case_total_cents(case)
                        cur.executemany("INSERT INTO snapshot_rows VALUES(%s,%s,%s,%s)", values)
                observed = hashlib.sha256()
                seen = 0
                with target.cursor(name="verify_" + uuid.uuid4().hex) as cur:
                    cur.itersize = 100
                    cur.execute("SELECT ordinal,data FROM snapshot_rows WHERE source_db=%s AND source_table=%s ORDER BY ordinal", (database["name"],name))
                    for ordinal, raw in cur:
                        raw = bytes(raw)
                        if ordinal != seen:
                            raise ValueError("Ordinal mismatch")
                        observed.update(len(raw).to_bytes(8,"big"))
                        observed.update(raw)
                        seen += 1
                if n != seen or expected.digest() != observed.digest():
                    raise ValueError("Exact record reconciliation failed")
                if name in known and known[name]["row_count"] is not None and known[name]["row_count"] != n:
                    raise ValueError("Inventory count mismatch")
                target.execute("INSERT INTO snapshot_tables VALUES(%s,%s,%s,%s,%s)",
                    (database["name"],name,json.dumps({"columns":cols,"inventory":known.get(name)}),n,expected.hexdigest()))
                results.append({"database":database["name"],"table":name,"rows":n,"columns":cols})
            # Preserve SQL definitions separately without executing them.
            ddl = list(source.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
            raw = encoded_row([json.dumps(ddl,ensure_ascii=True,separators=(",",":"))])
            target.execute("INSERT INTO snapshot_rows VALUES(%s,%s,0,%s)", (database["name"],"__sqlite_schema__",raw))
            if bytes(target.execute("SELECT data FROM snapshot_rows WHERE source_db=%s AND source_table='__sqlite_schema__'", (database["name"],)).fetchone()[0]) != raw:
                raise ValueError("Schema definition mismatch")
    target.commit()
    # Read financial fields back from the committed PostgreSQL archival records.
    case_cols = next(t["columns"] for t in results if t["database"] == "kurtex.sqlite3" and t["table"] == "cases")
    case_index = case_cols.index("data_json")
    id_index = case_cols.index("id")
    actual_count = actual_cents = 0
    with target.cursor(name="financial_reconciliation") as cur:
        cur.execute("SELECT data FROM snapshot_rows WHERE source_db='kurtex.sqlite3' AND source_table='cases' ORDER BY ordinal")
        for (raw,) in cur:
            row = json.loads(bytes(raw))
            case = json.loads(row[case_index][1])
            if str(case["id"]) != row[id_index][1]:
                raise ValueError("PostgreSQL case identity mismatch")
            actual_count += 1
            actual_cents += case_total_cents(case)
    if actual_count != case_count or actual_cents != case_cents:
        raise ValueError("Financial reconciliation failed")
    return {"database_count":len(report["databases"]), "tables":results,
            "table_count":len(results), "record_count":sum(t["rows"] for t in results),
            "cases":case_count, "exact_rows_verified":True, "financial_cents_match":True,
            "application_schema_ready":False, "external_attachments_verified":False}


def run():
    store, bucket = client()
    try:
        point = latest_point(store, bucket)
        with tempfile.TemporaryDirectory(prefix="kurtex-real-rehearsal-") as tmp:
            root = Path(tmp)
            for item in point["files"]:
                download(store,bucket,item,root/item["name"])
            manifest = root/"manifest.json"
            manifest.write_text(json.dumps(point), encoding="utf-8")
            report = inventory(root,manifest)
            if report["foreign_key_violations"]:
                raise ValueError("Source foreign key violation")
            with isolated_database(os.environ["KURTEX_ARCHIVE_ADMIN_URL"]) as target:
                result = transfer(root,report,target)
                if inventory(root,manifest) != report:
                    raise ValueError("Source inventory changed")
            return dict(result, backup_created_at=point["created_at"],
                        temporary_database_removed=True, scope="real-data archival rehearsal")
    finally:
        store.close()


def main():
    if os.environ.get("KURTEX_RUNTIME") != "archive-rehearsal" or os.environ.get("BOT_TOKEN") or os.environ.get("DATABASE_URL"):
        raise RuntimeError("Dedicated isolated archive runtime required")
    state = {"ready":False}

    def job():
        try:
            result = run()
            for table in result.pop("tables"):
                print("[ARCHIVE TABLE] " + json.dumps(table,sort_keys=True),flush=True)
            print("[ARCHIVE REHEARSAL] " + json.dumps(result,sort_keys=True),flush=True)
            state["ready"] = True
        except Exception as exc:
            # Do not print SQL errors or connection strings; may contain data.
            print("[ARCHIVE REHEARSAL] FAILED " + type(exc).__name__,flush=True)
            state["failed"] = True

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health/live","/health/ready"):
                self.send_error(404);return
            ok = self.path == "/health/live" or state["ready"]
            self.send_response(200 if ok else 503)
            self.end_headers()
            self.wfile.write(b'OK' if ok else b'NOT READY')
        def log_message(self,*_):
            pass

    threading.Thread(target=job,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("PORT","8080"))),Handler).serve_forever()


if __name__ == "__main__":
    main()
