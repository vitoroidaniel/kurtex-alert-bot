"""One-use Kurtex sign-in codes, issued in an authenticated Telegram private chat."""
import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

def _connection(data_dir):
    con = sqlite3.connect(Path(data_dir) / "web_account_codes.sqlite3", timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS web_codes (digest TEXT PRIMARY KEY, uid INTEGER NOT NULL, expires INTEGER NOT NULL)")
    return con

def issue_code(data_dir, uid):
    code = secrets.token_urlsafe(24)
    with closing(_connection(data_dir)) as con, con:
        con.execute("DELETE FROM web_codes WHERE expires < ? OR uid = ?", (int(time.time()), int(uid)))
        con.execute("INSERT INTO web_codes VALUES (?, ?, ?)", (hashlib.sha256(code.encode()).hexdigest(), int(uid), int(time.time()) + 300))
    return code

def consume_code(data_dir, code, expected_uid=None):
    if not isinstance(code, str) or len(code) != 32:
        return None
    digest = hashlib.sha256(code.encode()).hexdigest()
    with closing(_connection(data_dir)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT uid FROM web_codes WHERE digest = ? AND expires >= ?", (digest, int(time.time()))).fetchone()
        if not row or (expected_uid is not None and row[0] != expected_uid):
            return None
        con.execute("DELETE FROM web_codes WHERE digest = ?", (digest,))
        return row[0]
