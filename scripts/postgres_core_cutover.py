"""One-time staging core database migration with a verified off-volume backup.

Run in the staging startup maintenance window, before Telegram or the API
starts. No other process may write the SQLite volume during or after cutover.
The source is kept for recovery; PostgreSQL is never overwritten on restart.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import uuid
from psycopg import sql
from psycopg.types.json import Jsonb
from backend.storage.postgres_runtime import pool
from backend.storage.postgres_core_schema import SCHEMA
from scripts.postgres_rehearsal import fingerprint

TABLES = ("meta","cases","users","shifts","user_shifts","active_alerts",
          "preferences","role_permissions","notifications","kv_state","bot_feedback",
          "bot_feedback_messages","dashboard_release_notes","feedback_private_notes",
          "feedback_note_reactions","case_notes","case_attachments","case_events",
          "workspace_move_receipts","workspace_presence")
SEQUENCES = {"cases":"rowid","case_events":"id","bot_feedback_messages":"id",
             "feedback_private_notes":"id","dashboard_release_notes":"id"}
FTS_TABLES = {"v2_case_fts","v2_case_fts_data","v2_case_fts_idx","v2_case_fts_content",
              "v2_case_fts_docsize","v2_case_fts_config"}


def copy_core(source,target):
    existing={r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if set(TABLES)-existing or existing-set(TABLES)-FTS_TABLES-{"sqlite_sequence","sqlite_stat1","sqlite_stat4"}:
        raise RuntimeError("Unexpected legacy core table inventory")
    for table in TABLES:
        cols=[r[1] for r in source.execute('PRAGMA table_info("'+table+'")')]
        target_cols={r[0] for r in target.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema='kurtex_core' AND table_name=%s",(table,))}
        if set(cols)!=(target_cols-({"rowid"} if table=="cases" else set())):
            raise RuntimeError("Legacy core column inventory mismatch: "+table)
        if table=="cases":
            cols.append("rowid")
        # Explicit names, native COPY and streamed reconciliation.
        quoted=",".join('"'+name.replace('"','""')+'"' for name in cols)
        query="SELECT "+quoted+" FROM "+table
        colsql=sql.SQL(",").join(map(sql.Identifier,cols))
        with target.cursor() as cur:
            with cur.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(sql.Identifier("kurtex_core",table),colsql)) as writer:
                for row in source.execute(query):
                    writer.write_row(tuple(row))
        expected=fingerprint(source.execute(query))
        with target.cursor(name="verify_"+uuid.uuid4().hex) as cursor:
            cursor.execute(sql.SQL("SELECT {} FROM {}").format(colsql,sql.Identifier("kurtex_core",table)))
            actual=fingerprint(cursor)
        if expected!=actual:
            raise RuntimeError("Core reconciliation failed: "+table)
        yield table,actual[0]
    for table,column in SEQUENCES.items():
        qualified="kurtex_core."+table
        highest=target.execute(sql.SQL("SELECT coalesce(max({}),0) FROM {}").format(
            sql.Identifier(column),sql.Identifier("kurtex_core",table))).fetchone()[0]
        if table!="cases" and "sqlite_sequence" in existing:
            legacy=source.execute("SELECT seq FROM sqlite_sequence WHERE name=?",(table,)).fetchone()
            highest=max(highest,legacy[0] if legacy else 0)
        target.execute("SELECT setval(pg_get_serial_sequence(%s,%s),%s,%s)",
                       (qualified,column,max(1,highest),highest>0))


def initialize(root):
    if (os.getenv("RAILWAY_PROJECT_ID"),os.getenv("RAILWAY_ENVIRONMENT_ID"),str(Path(root).resolve())) != (
        "b34e4565-81c2-4626-acd4-8437ef1dc77f","2af7bf16-bac3-463f-a080-1fbd2148ee22","/app/data"):
        raise RuntimeError("Core migration limited to Kurtex Staging")
    with pool().connection() as target,target.transaction():
        target.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex-core-migrate-v1',0))")
        target.execute("SET LOCAL statement_timeout='120s'")
        if target.execute("SELECT to_regclass('kurtex_core.migration_receipt')").fetchone()[0]:
            row=target.execute("SELECT counts FROM kurtex_core.migration_receipt WHERE version=1").fetchone()
            if not row:
                raise RuntimeError("Incomplete PostgreSQL core schema")
            return {"already_migrated":True,"counts":row[0]}
        if target.execute("SELECT to_regnamespace('kurtex_core')").fetchone()[0]:
            raise RuntimeError("Unrecognized core schema already exists")
        # Existing SQLite migration/normalization is explicitly run only as a
        # one-time source preparation step, never through PostgreSQL runtime.
        from backend.storage import db
        from scripts.cleanup_staging_fixtures import backup
        source_conn,_=db._ensure_ready(root)
        with closing(source_conn) as source:
            source.execute("BEGIN IMMEDIATE")
            try:
                if source.execute("PRAGMA integrity_check").fetchall()[0][0]!="ok" or source.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("Legacy database integrity failure")
                backup_key=backup(Path(root)/"kurtex.sqlite3")
                target.execute("CREATE SCHEMA kurtex_core")
                target.execute("SET LOCAL search_path TO kurtex_core, pg_catalog")
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        target.execute(statement)
                counts=dict(copy_core(source,target))
                target.execute("""CREATE TABLE migration_receipt(
                    version integer PRIMARY KEY, counts jsonb NOT NULL, backup_key text NOT NULL,
                    completed_at timestamptz NOT NULL DEFAULT now())""")
                target.execute("INSERT INTO migration_receipt(version,counts,backup_key) VALUES(1,%s,%s)",
                               (Jsonb(counts),backup_key))
                # Exercise the real case mutation repository and normalized children
                # against PostgreSQL before publishing the migration. No fixture persists.
                from backend.storage.postgres_core import Connection
                from backend.storage.case_store import _upsert_case_row
                target.execute("SAVEPOINT core_smoke")
                adapter=Connection(target)
                cid="core-smoke-"+uuid.uuid4().hex
                case={"id":cid,"status":"reported","opened_at":"2026-01-01T00:00:00+00:00",
                      "board_stage":"monitoring","workspace_notes":[{"id":cid+"-note","text":"rollback fixture"}]}
                _upsert_case_row(adapter,case,event_type="created")
                saved=adapter.execute("SELECT data_json,board_stage,notes_count FROM cases WHERE id=?",(cid,)).fetchone()
                if not saved or json.loads(saved[0])!=case or saved["board_stage"]!="monitoring" or saved["notes_count"]!=1:
                    raise RuntimeError("Core case mutation smoke check failed")
                if adapter.execute("SELECT count(*) FROM case_events WHERE case_id=?",(cid,)).fetchone()[0]!=1:
                    raise RuntimeError("Core event smoke check failed")
                if adapter.execute("SELECT count(*) FROM case_notes WHERE case_id=?",(cid,)).fetchone()[0]!=1:
                    raise RuntimeError("Core conversation smoke check failed")
                if adapter.execute("SELECT count(*) FROM cases WHERE id=? AND core_search_document(data_json) @@ plainto_tsquery('pg_catalog.simple',?)",(cid,"rollback")).fetchone()[0]!=1:
                    raise RuntimeError("Core indexed search smoke check failed")
                target.execute("ROLLBACK TO SAVEPOINT core_smoke")
                target.execute("RELEASE SAVEPOINT core_smoke")
                if target.execute("SELECT count(*) FROM cases WHERE id=%s",(cid,)).fetchone()[0]:
                    raise RuntimeError("Core smoke test rollback failed")
                # Source is unchanged; startup must be the only writer during cutover.
                source.execute("ROLLBACK")
            except BaseException:
                if source.in_transaction:
                    source.execute("ROLLBACK")
                raise
    return {"already_migrated":False,"counts":counts}
