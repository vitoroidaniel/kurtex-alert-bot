"""Copy a verified SQLite backup into a NEW isolated PostgreSQL rehearsal schema.

Never points the application at PostgreSQL, changes the source, or drops data.
Run with KURTEX_REHEARSAL_DATABASE_URL configured privately; do not pass secrets
on the command line. A failed copy or checksum comparison rolls back the schema.
"""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid
from psycopg import sql
from psycopg_pool import ConnectionPool
from backend.storage.v2_projection import case_projection

TYPES = {"TEXT":"text", "INTEGER":"bigint", "REAL":"double precision", "BLOB":"bytea",
         "INT":"bigint", "BIGINT":"bigint", "DOUBLE":"double precision", "FLOAT":"double precision"}
MOD = 1 << 256

def ident(name):
    return '"' + name.replace('"', '""') + '"'

def fingerprint(rows):
    """Order-independent count and two SHA-256 accumulators, bounded memory."""
    count = total = xor = 0
    def encode(value):
        if isinstance(value, (bytes, bytearray, memoryview)):
            return {"binary_hex": bytes(value).hex()}
        raise TypeError("Unexpected database value type")
    for row in rows:
        digest = int.from_bytes(hashlib.sha256(json.dumps(list(row), ensure_ascii=False,
                    separators=(",", ":"), default=encode).encode()).digest(), "big")
        count += 1
        total = (total + digest) % MOD
        xor ^= digest
    return count, f"{total:064x}", f"{xor:064x}"

def table_definition(source, table):
    info = source.execute("PRAGMA table_info(" + ident(table) + ")").fetchall()
    if not info:
        raise ValueError("No columns in " + table)
    cols = []
    keys = []
    for _, name, declared, notnull, default, pk in info:
        kind = TYPES.get(declared.strip().upper())
        if not kind:
            raise ValueError("Unsupported SQLite column type in " + table + "." + name)
        cols.append((name,kind,bool(notnull)))
        if pk:
            keys.append((pk,name))
    return cols, [name for _,name in sorted(keys)]

def copy_table(source, target, schema, table):
    cols, keys = table_definition(source, table)
    names = [name for name,_,_ in cols]
    qualified = sql.Identifier(schema,table)
    defs = [sql.SQL("{} {}{}").format(sql.Identifier(name),sql.SQL(kind),
             sql.SQL(" NOT NULL" if required else "")) for name,kind,required in cols]
    if keys:
        defs.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(map(sql.Identifier,keys))))
    target.execute(sql.SQL("CREATE TABLE {} ({})").format(qualified,sql.SQL(",").join(defs)))
    select = "SELECT " + ",".join(map(ident,names)) + " FROM " + ident(table)
    source_rows = source.execute(select)
    with target.cursor() as cursor:
        with cursor.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(qualified,sql.SQL(",").join(map(sql.Identifier,names)))) as writer:
            for row in source_rows:
                writer.write_row(row)
    expected = fingerprint(source.execute(select))
    with target.cursor(name="verify_"+uuid.uuid4().hex) as cursor:
        cursor.execute(sql.SQL("SELECT {} FROM {}").format(sql.SQL(",").join(map(sql.Identifier,names)),qualified))
        actual = fingerprint(cursor)
    if expected != actual:
        raise RuntimeError("Raw row reconciliation failed: " + table)
    return {"rows":expected[0],"sha256_sum":expected[1],"sha256_xor":expected[2]}

DDL = (
    """CREATE TABLE v2_case_summary (
        case_id text PRIMARY KEY REFERENCES cases(id), status text NOT NULL, board_stage text NOT NULL,
        agent_id text NOT NULL, unit_number text NOT NULL, driver text NOT NULL, equipment text NOT NULL,
        shop text NOT NULL, issue_category text NOT NULL, report_day date, opened_at timestamptz, closed_at timestamptz,
        amount_cents bigint CHECK (amount_cents >= 0), simulated boolean NOT NULL, testing boolean NOT NULL,
        board_hidden boolean NOT NULL, notes_count bigint NOT NULL, attachment_count bigint NOT NULL,
        board_rank double precision NOT NULL, priority text NOT NULL, issue_text text NOT NULL, updated_at timestamptz)""",
    """CREATE TABLE v2_case_notes (
        case_id text NOT NULL REFERENCES v2_case_summary(case_id), source text NOT NULL, ordinal integer NOT NULL,
        legacy_id text NOT NULL, category text NOT NULL, created_at_raw text NOT NULL, data_json jsonb NOT NULL,
        author_id text NOT NULL, author_name text NOT NULL, body text NOT NULL, reply_to_id text NOT NULL,
        pinned boolean NOT NULL, edited_at_raw text NOT NULL, deleted_at_raw text NOT NULL,
        PRIMARY KEY(case_id,source,ordinal))""",
    """CREATE TABLE v2_case_files (
        case_id text NOT NULL REFERENCES v2_case_summary(case_id), source text NOT NULL, ordinal integer NOT NULL,
        legacy_id text NOT NULL, category text NOT NULL, created_at_raw text NOT NULL, data_json jsonb NOT NULL,
        file_name text NOT NULL, size_bytes bigint CHECK(size_bytes>=0), extension text NOT NULL, proof_type text NOT NULL,
        telegram_file_id text NOT NULL, uploader_id text NOT NULL, PRIMARY KEY(case_id,source,ordinal))""",
    """CREATE TABLE v2_case_history (
        case_id text NOT NULL REFERENCES v2_case_summary(case_id), source text NOT NULL, ordinal integer NOT NULL,
        legacy_id text NOT NULL, category text NOT NULL, created_at_raw text NOT NULL, data_json jsonb NOT NULL,
        action text NOT NULL, actor_id text NOT NULL, actor_name text NOT NULL, from_value text NOT NULL,
        to_value text NOT NULL, PRIMARY KEY(case_id,source,ordinal))""",
    "CREATE INDEX v2_report_day_cursor ON v2_case_summary(report_day DESC,case_id DESC)",
    "CREATE INDEX v2_active_lane_cursor ON v2_case_summary(board_stage,agent_id,board_rank,report_day DESC,case_id) WHERE status='reported' AND closed_at IS NULL AND NOT board_hidden",
    "CREATE INDEX v2_unit_history ON v2_case_summary(unit_number,report_day DESC,case_id)",
    "CREATE INDEX v2_repair_spend ON v2_case_summary(report_day,equipment) INCLUDE(amount_cents,shop,unit_number) WHERE NOT simulated AND NOT testing AND amount_cents IS NOT NULL",
    "CREATE INDEX v2_note_cursor ON v2_case_notes(case_id,created_at_raw DESC,ordinal DESC)",
    "CREATE INDEX v2_file_category_cursor ON v2_case_files(case_id,category,created_at_raw DESC,ordinal DESC)",
    "CREATE INDEX v2_history_cursor ON v2_case_history(case_id,created_at_raw DESC,ordinal DESC)",
)
PROJECTIONS = ("v2_case_summary","v2_case_notes","v2_case_files","v2_case_history")

def build_projections(source,target,schema):
    # All DDL references are confined to the new schema; identifiers never come from JSON.
    target.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(schema)))
    for statement in DDL:
        target.execute(statement)
    counts = [0]*4
    amount_total = 0
    # Each pass streams source rows; COPY keeps memory proportional to one case.
    for index, name in enumerate(PROJECTIONS):
        with target.cursor() as cursor:
            with cursor.copy(sql.SQL("COPY {} FROM STDIN").format(sql.Identifier(schema,name))) as writer:
                for cid, payload in source.execute("SELECT id,data_json FROM cases"):
                    projected = case_projection(str(cid),json.loads(payload))
                    rows = [projected[0]] if index == 0 else projected[index]
                    for row in rows:
                        writer.write_row(row)
                        counts[index] += 1
                        if index == 0:
                            amount_total += row[12] or 0
    for name,count in zip(PROJECTIONS,counts):
        actual = target.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(schema,name))).fetchone()[0]
        if actual != count:
            raise RuntimeError("Projection count mismatch: "+name)
    actual_amount = target.execute("SELECT COALESCE(SUM(amount_cents),0) FROM v2_case_summary").fetchone()[0]
    if actual_amount != amount_total:
        raise RuntimeError("Financial projection total mismatch")
    for name in PROJECTIONS:
        target.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(schema,name)))
    return {"counts":dict(zip(PROJECTIONS,counts)),"parsed_amount_cents_all_records":amount_total}

def migrate(path, dsn, schema):
    if not re.fullmatch(r"kurtex_rehearsal_[a-z0-9_]{1,36}", schema):
        raise ValueError("Use a new schema named kurtex_rehearsal_<identifier>")
    path = Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as source:
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("Source integrity check failed")
        if source.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Source foreign key violations")
        tables = [row[0] for row in source.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        if "cases" not in tables or any(t in PROJECTIONS for t in tables):
            raise ValueError("Unexpected source schema")
        with ConnectionPool(conninfo=dsn,min_size=1,max_size=2,timeout=10,
                            kwargs={"connect_timeout":10,"application_name":"kurtex-v2-rehearsal"},open=False) as pool:
            with pool.connection() as target:
                with target.transaction():
                    # Deliberately no IF NOT EXISTS, no DROP and no overwrite.
                    target.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
                    raw = {table:copy_table(source,target,schema,table) for table in tables}
                    projected = build_projections(source,target,schema)
        return {"schema":schema,"raw_tables":raw,"projection":projected,
                "scope":"Rehearsal only. Raw tables preserve values and primary keys, not all runtime constraints/defaults. Files and other databases are not copied."}

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("backup")
    p.add_argument("--schema",required=True)
    args = p.parse_args()
    dsn = os.environ.get("KURTEX_REHEARSAL_DATABASE_URL")
    if not dsn:
        p.error("KURTEX_REHEARSAL_DATABASE_URL is required")
    try:
        print(json.dumps(migrate(args.backup,dsn,args.schema),indent=2))
    except Exception as exc:
        # PostgreSQL errors may include row values; do not emit them in shared logs.
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        raise SystemExit(1) from None
