"""Native PostgreSQL web security repository for isolated migrated schemas.

No SQLite fallback, schema creation or secret logging. Preserve the existing
session digest format, authenticator derivation and replay protection.
"""
import hmac
import re
import secrets
import time

from psycopg import sql
from backend.storage.web_security import TTL, STEP_TTL, digest, secret, code_at


class PostgresWebSecurity:
    def __init__(self, pg, schema):
        if not re.fullmatch(r"kurtex_security_[a-f0-9]{32}", schema):
            raise ValueError("Only isolated security rehearsal schemas are supported")
        self.pg = pg
        self.sessions = sql.Identifier(schema, "sessions")
        self.limits = sql.Identifier(schema, "limits")
        self.settings = sql.Identifier(schema, "settings")
        self.totp = sql.Identifier(schema, "totp")

        self.parents = sql.Identifier(schema,"session_parents")

    def _active(self, fields):
        return sql.SQL("SELECT " + fields + " FROM {} s LEFT JOIN {} link ON s.id=link.child_id "
                       "LEFT JOIN {} p ON link.parent_id=p.id AND s.uid=p.uid AND p.client='backend' "
                       "WHERE s.uid=%s AND s.revoked=0 AND s.expires>%s AND "
                       "((s.client NOT IN ('desktop','live-board') AND link.child_id IS NULL) "
                       "OR (p.revoked=0 AND p.expires>%s))").format(self.sessions,self.parents,self.sessions)

    def issue(self, uid, client, *, parent_id=None):
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        with self.pg.transaction() as conn:
            conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s").format(self.sessions), (now-7*86400,))
            if client in ("desktop","live-board"):
                if not parent_id or not conn.execute(sql.SQL(
                        "SELECT id FROM {} WHERE id=%s AND uid=%s AND client='backend' AND revoked=0 AND expires>%s FOR SHARE")
                        .format(self.sessions),(parent_id,int(uid),now)).fetchone():
                    raise ValueError("Browser session expired")
                conn.execute(sql.SQL("INSERT INTO {} (child_id,parent_id) VALUES(%s,%s)").format(self.parents),
                             (digest(token),parent_id))
            conn.execute(sql.SQL("INSERT INTO {} (id,uid,client,created,seen,expires,revoked) "
                                 "VALUES(%s,%s,%s,%s,%s,%s,0)").format(self.sessions),
                         (digest(token), int(uid), str(client)[:24], now, now, now+TTL))
        return token

    def active_session(self, uid, token):
        """Check a registered session without extending it or accepting legacy grace."""
        if not isinstance(token, str) or not token or len(token) > 128:
            return False
        with self.pg.transaction(read_only=True) as conn:
            now = int(time.time())
            row = conn.execute(self._active("1")+sql.SQL(" AND s.id=%s"), (int(uid), now, now, digest(token))).fetchone()
            return row is not None

    def valid(self, uid, token):
        now = int(time.time())
        with self.pg.transaction() as conn:
            if not token:
                row = conn.execute(sql.SQL("SELECT value FROM {} WHERE key='legacy_until'")
                                   .format(self.settings)).fetchone()
                return bool(row and now < row["value"])
            row = conn.execute(self._active("s.seen")+sql.SQL(" AND s.id=%s FOR UPDATE OF s"),
                               (int(uid), now, now, digest(token))).fetchone()
            if not row:
                return False
            if now-row["seen"] >= 300:
                conn.execute(sql.SQL("UPDATE {} SET seen=GREATEST(seen,%s) WHERE id=%s AND uid=%s AND revoked=0")
                             .format(self.sessions), (now, digest(token), int(uid)))
            return True

    def registered(self, uid, token):
        return bool(token and self.valid(uid, token))

    def list_sessions(self, uid, token):
        with self.pg.transaction(read_only=True) as conn:
            now = int(time.time())
            rows = conn.execute(self._active("s.id,s.client,s.created,s.seen,s.expires")+
                                sql.SQL(" ORDER BY s.seen DESC LIMIT 100"), (int(uid),now,now)).fetchall()
        return [dict(row, current=row["id"] == digest(token)) for row in rows]

    def revoke(self, uid, session_id):
        if not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-f]{64}", session_id):
            return False
        with self.pg.transaction() as conn:
            return conn.execute(sql.SQL("UPDATE {} SET revoked=1 WHERE id=%s AND uid=%s AND revoked=0")
                                .format(self.sessions), (session_id, int(uid))).rowcount == 1

    def attempt(self, key, limit=15, seconds=300):
        if type(limit) is not int or not 1 <= limit <= 10000 or type(seconds) is not int or not 1 <= seconds <= 86400:
            raise ValueError("Invalid rate limit")
        now = int(time.time())
        hashed = digest(key)
        with self.pg.transaction() as conn:
            # One atomic upsert handles concurrent first requests and window resets.
            row = conn.execute(sql.SQL(
                "INSERT INTO {} AS current_limit (key,\"window\",count) VALUES(%s,%s,1) "
                "ON CONFLICT(key) DO UPDATE SET "
                "\"window\"=CASE WHEN current_limit.\"window\"<=%s THEN excluded.\"window\" ELSE current_limit.\"window\" END,"
                "count=CASE WHEN current_limit.\"window\"<=%s THEN 1 ELSE current_limit.count+1 END "
                "WHERE current_limit.\"window\"<=%s OR current_limit.count<%s RETURNING count"
            ).format(self.limits), (hashed, now, now-seconds, now-seconds, now-seconds, limit)).fetchone()
            return row is not None

    def enrollment(self, uid, key):
        nonce = secrets.token_hex(24)
        with self.pg.transaction() as conn:
            row = conn.execute(sql.SQL(
                "INSERT INTO {} AS current_totp (uid,nonce,enabled,last_step,created) VALUES(%s,%s,0,-1,%s) "
                "ON CONFLICT(uid) DO UPDATE SET nonce=excluded.nonce,enabled=0,last_step=-1,created=excluded.created "
                "WHERE current_totp.enabled=0 RETURNING uid"
            ).format(self.totp), (int(uid), nonce, int(time.time()))).fetchone()
            if not row:
                raise ValueError("Authenticator already enabled.")
        return secret(key, uid, nonce)

    def enabled(self, uid):
        with self.pg.transaction(read_only=True) as conn:
            row = conn.execute(sql.SQL("SELECT enabled FROM {} WHERE uid=%s").format(self.totp), (int(uid),)).fetchone()
        return bool(row and row["enabled"])

    def verify(self, uid, key, code, enroll=False):
        if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
            return False
        if not self.attempt("totp:" + str(uid), limit=6, seconds=300):
            return False
        now = int(time.time())
        with self.pg.transaction() as conn:
            row = conn.execute(sql.SQL("SELECT * FROM {} WHERE uid=%s FOR UPDATE").format(self.totp), (int(uid),)).fetchone()
            if not row or (enroll and (row["enabled"] or now-row["created"] > STEP_TTL)) or (not enroll and not row["enabled"]):
                return False
            seed = secret(key, uid, row["nonce"])
            for step in range(now//30-1, now//30+2):
                if step > row["last_step"] and hmac.compare_digest(code, code_at(seed, step)):
                    return conn.execute(sql.SQL("UPDATE {} SET enabled=1,last_step=%s WHERE uid=%s AND last_step<%s")
                                        .format(self.totp), (step, int(uid), step)).rowcount == 1
            return False

    def prune_expired(self):
        """Maintenance worker may call this without modifying active sessions."""
        now = int(time.time())
        with self.pg.transaction() as conn:
            sessions = conn.execute(sql.SQL("DELETE FROM {} WHERE expires<%s").format(self.sessions), (now-7*86400,)).rowcount
            limits = conn.execute(sql.SQL("DELETE FROM {} WHERE \"window\"<%s").format(self.limits), (now-86400,)).rowcount
            return {"sessions": sessions, "limits": limits}
