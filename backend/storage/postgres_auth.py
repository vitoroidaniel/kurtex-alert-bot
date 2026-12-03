"""PostgreSQL sign-in tokens and remember grants; staging runtime.

One-time migration preserves pending Telegram cleanup records. Existing SQLite
login codes and remember grants are intentionally invalidated, not replayed
into PostgreSQL. Existing signed browser sessions are not changed here.
"""
import sqlite3
from contextlib import closing
from pathlib import Path
from backend.storage.postgres_runtime import transaction
from backend.storage.postgres_domains import DomainRepository

class Runtime:
    transaction = staticmethod(transaction)

auth = DomainRepository(Runtime())

def initialize(root):
    root = Path(root)
    with transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex-auth-v1',0))")
        conn.execute("CREATE SCHEMA IF NOT EXISTS kurtex_runtime")
        conn.execute("""CREATE TABLE IF NOT EXISTS kurtex_runtime.migrations (
            name text PRIMARY KEY, completed_at timestamptz NOT NULL DEFAULT now())""")
        if not conn.execute("SELECT 1 FROM kurtex_runtime.migrations WHERE name='sso-v1'").fetchone():
            conn.execute("""CREATE TABLE kurtex_runtime.sso_codes (
                digest text PRIMARY KEY, expires bigint NOT NULL)""")
            conn.execute("CREATE INDEX sso_codes_expiry ON kurtex_runtime.sso_codes(expires)")
            conn.execute("INSERT INTO kurtex_runtime.migrations(name) VALUES ('sso-v1')")
        if conn.execute("SELECT 1 FROM kurtex_runtime.migrations WHERE name='auth-v1'").fetchone():
            return
        conn.execute("""CREATE TABLE kurtex_runtime.web_codes (
            digest text PRIMARY KEY, uid bigint NOT NULL, expires bigint NOT NULL)""")
        conn.execute("CREATE INDEX web_codes_uid ON kurtex_runtime.web_codes(uid)")
        conn.execute("CREATE INDEX web_codes_expiry ON kurtex_runtime.web_codes(expires)")
        conn.execute("""CREATE TABLE kurtex_runtime.web_code_messages (
            chat_id bigint NOT NULL, message_id bigint NOT NULL, expires bigint NOT NULL,
            PRIMARY KEY(chat_id,message_id))""")
        conn.execute("CREATE INDEX web_code_messages_expiry ON kurtex_runtime.web_code_messages(expires)")
        conn.execute("""CREATE TABLE kurtex_runtime.remember_grants (
            digest text PRIMARY KEY, uid bigint NOT NULL, expires bigint NOT NULL)""")
        conn.execute("CREATE INDEX remember_grants_expiry ON kurtex_runtime.remember_grants(expires)")
        legacy=root/"web_account_codes.sqlite3"
        if legacy.exists():
            with closing(sqlite3.connect(legacy.resolve().as_uri()+"?mode=ro",uri=True)) as source:
                source.execute("PRAGMA query_only=ON")
                source.execute("BEGIN")
                rows=source.execute("SELECT chat_id,message_id,expires FROM web_code_messages ORDER BY chat_id,message_id").fetchall()
                with conn.cursor() as cur:
                    cur.executemany("INSERT INTO kurtex_runtime.web_code_messages VALUES (%s,%s,%s)",rows)
                actual=conn.execute("SELECT chat_id,message_id,expires FROM kurtex_runtime.web_code_messages ORDER BY chat_id,message_id").fetchall()
                if actual!=rows:
                    raise RuntimeError("Authentication cleanup migration mismatch")
        conn.execute("INSERT INTO kurtex_runtime.migrations(name) VALUES ('auth-v1')")
