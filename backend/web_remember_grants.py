"""Revocable browser-bound remember-me grants; no raw credentials on disk."""
import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

TTL = 30 * 24 * 60 * 60

def _pg():
    from backend.storage.postgres_auth import auth
    return auth

def _postgres_enabled():
    return bool(os.getenv("KURTEX_RUNTIME_DATABASE_URL"))


def _connect(data_dir):
    con = sqlite3.connect(Path(data_dir) / "web_remember_grants.sqlite3", timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS grants (digest TEXT PRIMARY KEY, uid INTEGER NOT NULL, expires INTEGER NOT NULL)")
    return con

def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()

def _valid(token):
    return isinstance(token, str) and len(token) == 43 and token.isascii() and all(c.isalnum() or c in "-_" for c in token)

def issue(data_dir, uid):
    if _postgres_enabled():
        return _pg().issue_grant(int(uid))
    token = secrets.token_urlsafe(32)
    with closing(_connect(data_dir)) as con, con:
        now = int(time.time())
        con.execute("DELETE FROM grants WHERE expires <= ?", (now,))
        con.execute("INSERT INTO grants VALUES (?, ?, ?)", (_digest(token), int(uid), now + TTL))
    return token

def active(data_dir, uid, token):
    if _postgres_enabled():
        return _pg().active_grant(int(uid), token)
    if not _valid(token):
        return False
    with closing(_connect(data_dir)) as con:
        return con.execute("SELECT 1 FROM grants WHERE digest=? AND uid=? AND expires>?", (_digest(token), int(uid), int(time.time()))).fetchone() is not None

def consume(data_dir, uid, token):
    """Atomically consume the old grant before a fresh grant is issued."""
    if _postgres_enabled():
        return _pg().consume_grant(int(uid), token)
    if not _valid(token):
        return False
    with closing(_connect(data_dir)) as con, con:
        cur = con.execute("DELETE FROM grants WHERE digest=? AND uid=? AND expires>?", (_digest(token), int(uid), int(time.time())))
        return cur.rowcount == 1

def revoke(data_dir, uid, token):
    if _postgres_enabled():
        return _pg().revoke_grant(int(uid), token)
    if _valid(token):
        with closing(_connect(data_dir)) as con, con:
            con.execute("DELETE FROM grants WHERE digest=? AND uid=?", (_digest(token), int(uid)))
