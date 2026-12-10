"""PostgreSQL persistence for Telegram report drafts and conversation steps."""
import re

from psycopg import sql

from backend.core.telegram_session_snapshot import (
    conversation_key,
    conversation_name,
    conversation_state,
    read_snapshot,
    session_json,
    telegram_id,
)


class PostgresTelegramSessions:
    def __init__(self, pg, schema):
        if not isinstance(schema, str) or not re.fullmatch(r"kurtex_aux_[a-f0-9]{32}", schema):
            raise ValueError("Verified auxiliary schema required for Telegram sessions")
        self.pg = pg
        self.schema = schema
        self.users = sql.Identifier(schema, "telegram_user_sessions")
        self.conversations = sql.Identifier(schema, "telegram_conversations")
        self.evidence = sql.Identifier(schema, "telegram_session_import")

    def import_snapshot(self, source, sha256):
        """Import and reconcile a single write-frozen draft snapshot in one transaction."""
        users, conversations = read_snapshot(source, sha256)
        states = {
            (name, tuple(key)): value
            for name, items in conversations.items()
            for key, value in items.items()
            if value is not None
        }
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.schema + ":telegram-sessions",))
            exists = conn.execute("SELECT to_regclass(%s) AS relation", (self.evidence.as_string(conn),)).fetchone()
            if exists["relation"] is not None:
                evidence = self._evidence(conn)
                if evidence["source_sha256"] != sha256:
                    raise RuntimeError("A different Telegram session snapshot is already imported")
                return evidence

            conn.execute(sql.SQL("""
                CREATE TABLE {} (user_id BIGINT PRIMARY KEY, data JSONB NOT NULL
                    CHECK (jsonb_typeof(data) = 'object'))
            """).format(self.users))
            conn.execute(sql.SQL("""
                CREATE TABLE {} (name TEXT NOT NULL, key JSONB NOT NULL CHECK (jsonb_typeof(key) = 'array'),
                    state JSONB NOT NULL CHECK (jsonb_typeof(state) IN ('number', 'string')),
                    PRIMARY KEY (name, key))
            """).format(self.conversations))
            conn.execute(sql.SQL("""
                CREATE TABLE {} (version INTEGER PRIMARY KEY CHECK (version = 1),
                    source_sha256 TEXT NOT NULL CHECK (length(source_sha256) = 64),
                    user_count INTEGER NOT NULL CHECK (user_count >= 0),
                    conversation_count INTEGER NOT NULL CHECK (conversation_count >= 0))
            """).format(self.evidence))
            with conn.cursor() as cursor:
                cursor.executemany(sql.SQL("INSERT INTO {} VALUES (%s, %s::jsonb)").format(self.users),
                                   [(uid, session_json(data)) for uid, data in users.items()])
                cursor.executemany(sql.SQL("INSERT INTO {} VALUES (%s, %s::jsonb, %s::jsonb)").format(self.conversations),
                                   [(name, session_json(list(key)), session_json(state))
                                    for (name, key), state in states.items()])
            actual_users = {row["user_id"]: row["data"]
                            for row in conn.execute(sql.SQL("SELECT user_id, data FROM {}").format(self.users))}
            actual_states = {(row["name"], tuple(row["key"])): row["state"]
                             for row in conn.execute(sql.SQL("SELECT name, key, state FROM {}").format(self.conversations))}
            if actual_users != users or actual_states != states:
                raise RuntimeError("PostgreSQL Telegram session reconciliation failed")
            conn.execute(sql.SQL("INSERT INTO {} VALUES (1, %s, %s, %s)").format(self.evidence),
                         (sha256, len(users), len(states)))
            return self._evidence(conn)

    def _evidence(self, conn):
        rows = conn.execute(sql.SQL("""
            SELECT version, source_sha256, user_count, conversation_count FROM {}
        """).format(self.evidence)).fetchall()
        if len(rows) != 1 or rows[0]["version"] != 1:
            raise RuntimeError("Unsupported or unverified Telegram session schema")
        return rows[0]

    def assert_ready(self):
        with self.pg.transaction(read_only=True) as conn:
            evidence = self._evidence(conn)
            conn.execute(sql.SQL("SELECT user_id, data FROM {} LIMIT 0").format(self.users))
            conn.execute(sql.SQL("SELECT name, key, state FROM {} LIMIT 0").format(self.conversations))
            return evidence

    def get_users(self):
        with self.pg.transaction(read_only=True) as conn:
            return {row["user_id"]: row["data"]
                    for row in conn.execute(sql.SQL("SELECT user_id, data FROM {}").format(self.users))}

    def update_user(self, uid, data):
        if not isinstance(data, dict):
            raise ValueError("Invalid Telegram user data")
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("""
                INSERT INTO {} (user_id, data) VALUES (%s, %s::jsonb)
                ON CONFLICT (user_id) DO UPDATE SET data = EXCLUDED.data
            """).format(self.users), (telegram_id(uid), session_json(data)))

    def drop_user(self, uid):
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE user_id = %s").format(self.users), (telegram_id(uid),))

    def get_conversations(self, name):
        name = conversation_name(name)
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(sql.SQL("SELECT key, state FROM {} WHERE name = %s").format(self.conversations), (name,))
            return {tuple(row["key"]): row["state"] for row in rows}

    def update_conversation(self, name, key, state):
        name = conversation_name(name)
        normalized = session_json(conversation_key(key))
        state = conversation_state(state)
        with self.pg.transaction() as conn:
            if state is None:
                conn.execute(sql.SQL("DELETE FROM {} WHERE name = %s AND key = %s::jsonb")
                             .format(self.conversations), (name, normalized))
            else:
                conn.execute(sql.SQL("""
                    INSERT INTO {} (name, key, state) VALUES (%s, %s::jsonb, %s::jsonb)
                    ON CONFLICT (name, key) DO UPDATE SET state = EXCLUDED.state
                """).format(self.conversations), (name, normalized, session_json(state)))
