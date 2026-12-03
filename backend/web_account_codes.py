"""Single-use web sign-in codes and persistent Telegram message cleanup."""
import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

CODE_TTL = 300
CODE_LENGTH = 10
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

def _pg():
    from backend.storage.postgres_auth import auth
    return auth

def _postgres_enabled():
    return bool(os.getenv("KURTEX_RUNTIME_DATABASE_URL"))


def _connection(data_dir):
    con = sqlite3.connect(Path(data_dir) / "web_account_codes.sqlite3", timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS web_codes (digest TEXT PRIMARY KEY, uid INTEGER NOT NULL, expires INTEGER NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS web_code_messages (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, expires INTEGER NOT NULL, PRIMARY KEY(chat_id, message_id))")
    return con

def issue_code(data_dir, uid):
    if _postgres_enabled():
        return _pg().issue_code(int(uid))
    with closing(_connection(data_dir)) as con, con:
        con.execute("DELETE FROM web_codes WHERE expires < ? OR uid = ?", (int(time.time()), int(uid)))
        while True:
            code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
            cur = con.execute("INSERT OR IGNORE INTO web_codes VALUES (?, ?, ?)", (hashlib.sha256(code.encode()).hexdigest(), int(uid), int(time.time()) + CODE_TTL))
            if cur.rowcount:
                return code

def consume_code(data_dir, code, expected_uid=None):
    if _postgres_enabled():
        return _pg().consume_code(code, expected_uid)
    if not isinstance(code, str) or len(code) > 64:
        return None
    code = code.strip()
    if len(code) != 32:  # Allow previously issued, still-valid codes during rollout.
        code = code.replace("-", "").replace(" ", "").upper()
        if len(code) != CODE_LENGTH or any(c not in ALPHABET for c in code):
            return None
    digest = hashlib.sha256(code.encode()).hexdigest()
    with closing(_connection(data_dir)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT uid FROM web_codes WHERE digest = ? AND expires >= ?", (digest, int(time.time()))).fetchone()
        if not row or (expected_uid is not None and row[0] != expected_uid):
            return None
        con.execute("DELETE FROM web_codes WHERE digest = ?", (digest,))
        return row[0]

def track_message(data_dir, chat_id, message_id):
    if _postgres_enabled():
        return _pg().track_code_message(int(chat_id), int(message_id))
    with closing(_connection(data_dir)) as con, con:
        con.execute("INSERT OR REPLACE INTO web_code_messages VALUES (?, ?, ?)", (int(chat_id), int(message_id), int(time.time()) + CODE_TTL))

def due_messages(data_dir):
    if _postgres_enabled():
        return _pg().due_code_messages()
    now = int(time.time())
    with closing(_connection(data_dir)) as con, con:
        con.execute("DELETE FROM web_codes WHERE expires < ?", (now,))
        # Telegram cannot delete ordinary messages older than 48 hours.
        con.execute("DELETE FROM web_code_messages WHERE expires < ?", (now - 47 * 3600,))
        return con.execute("SELECT chat_id, message_id FROM web_code_messages WHERE expires <= ? ORDER BY expires LIMIT 100", (now,)).fetchall()

def forget_message(data_dir, chat_id, message_id):
    if _postgres_enabled():
        return _pg().forget_code_message(chat_id, message_id)
    with closing(_connection(data_dir)) as con, con:
        con.execute("DELETE FROM web_code_messages WHERE chat_id=? AND message_id=?", (chat_id, message_id))
