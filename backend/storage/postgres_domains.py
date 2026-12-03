"""Phase 2 candidate repositories; not connected to the live application."""
import json
import hashlib
import secrets
import time
from psycopg.types.json import Jsonb

DDL = (
    """CREATE TABLE users (
        id bigint PRIMARY KEY, name text NOT NULL, username text NOT NULL,
        role text NOT NULL CHECK(role IN ('agent','super_admin','developer')),
        extra jsonb NOT NULL CHECK(jsonb_typeof(extra)='object'), updated_at_raw text NOT NULL)""",
    """CREATE TABLE role_permissions (role text PRIMARY KEY, pages jsonb NOT NULL
        CHECK(jsonb_typeof(pages)='array'))""",
    """CREATE TABLE shifts (id text PRIMARY KEY, name text NOT NULL,
        start_time text NOT NULL, end_time text NOT NULL, days jsonb NOT NULL,
        timezone text NOT NULL, enabled boolean NOT NULL,
        created_at_raw text NOT NULL, updated_at_raw text NOT NULL)""",
    """CREATE TABLE user_shifts (user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        shift_id text NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
        PRIMARY KEY(user_id,shift_id))""",
    """CREATE TABLE notifications (id text PRIMARY KEY, user_key text NOT NULL,
        created_at_raw text NOT NULL, seen boolean NOT NULL, payload jsonb NOT NULL)""",
    """CREATE INDEX notification_cursor ON notifications(user_key,created_at_raw DESC,id DESC)""",
    """CREATE TABLE preferences (user_id text PRIMARY KEY, payload jsonb NOT NULL,
        updated_at_raw text NOT NULL)""",
    """CREATE TABLE web_codes (digest text PRIMARY KEY, uid bigint NOT NULL, expires bigint NOT NULL)""",
    """CREATE INDEX web_codes_uid ON web_codes(uid)""",
    """CREATE INDEX web_codes_expiry ON web_codes(expires)""",
    """CREATE TABLE web_code_messages (chat_id bigint NOT NULL, message_id bigint NOT NULL,
        expires bigint NOT NULL, PRIMARY KEY(chat_id,message_id))""",
    """CREATE INDEX web_code_messages_expiry ON web_code_messages(expires)""",
    """CREATE TABLE remember_grants (digest text PRIMARY KEY, uid bigint NOT NULL, expires bigint NOT NULL)""",
    """CREATE INDEX remember_grants_expiry ON remember_grants(expires)""",
    """CREATE TABLE smart_lists (id text PRIMARY KEY, name text NOT NULL, fields jsonb NOT NULL,
        archived boolean NOT NULL, created_by text NOT NULL)""",
    """CREATE TABLE smart_list_entries (id text PRIMARY KEY, list_id text NOT NULL REFERENCES smart_lists(id),
        values_json jsonb NOT NULL, updated_by text NOT NULL, updated_at_raw text NOT NULL)""",
    """CREATE INDEX smart_list_entry_cursor ON smart_list_entries(list_id,updated_at_raw DESC,id DESC)""",
    """CREATE TABLE smart_list_audit (id bigint PRIMARY KEY, entry_id text, list_id text,
        actor text, action text, values_json jsonb, created_at_raw text)""",
    """CREATE INDEX smart_list_audit_cursor ON smart_list_audit(list_id,id DESC)""",
    """CREATE TABLE smart_list_appearance (list_id text PRIMARY KEY REFERENCES smart_lists(id),
        color text NOT NULL)""",
)


def json_value(raw):
    if raw is None:
        return None
    return Jsonb(json.loads(raw))


def flag(raw):
    if raw not in (0, 1):
        raise ValueError("Unexpected legacy boolean")
    return bool(raw)


# Explicit mappings; no guesses about missing tables or default values.
MAIN = (
    ("users", "users", "id,name,username,role,extra_json,updated_at", (4,), ()),
    ("role_permissions", "role_permissions", "role,pages_json", (1,), ()),
    ("shifts", "shifts", "id,name,start_time,end_time,days_json,timezone,enabled,created_at,updated_at", (4,), (6,)),
    ("user_shifts", "user_shifts", "user_id,shift_id", (), ()),
    ("notifications", "notifications", "id,user_key,created_at,seen,data_json", (4,), (3,)),
    ("preferences", "preferences", "user_id,data_json,updated_at", (1,), ()),
)
SMART = (
    ("lists", "smart_lists", "id,name,fields,archived,created_by", (2,), (3,)),
    ("entries", "smart_list_entries", "id,list_id,values_json,updated_by,updated_at", (2,), ()),
    ("entry_audit", "smart_list_audit", "id,entry_id,list_id,actor,action,values_json,created_at", (5,), ()),
    ("list_appearance", "smart_list_appearance", "list_id,color", (), ()),
)
CODES = (
    ("web_codes", "web_codes", "digest,uid,expires", (), ()),
    ("web_code_messages", "web_code_messages", "chat_id,message_id,expires", (), ()),
)
GRANTS = (("grants", "remember_grants", "digest,uid,expires", (), ()),)


def import_domain(source, target, mappings):
    from scripts.postgres_rehearsal import fingerprint
    result = {}
    for old, new, columns, json_cols, flags in mappings:
        query = "SELECT " + columns + " FROM " + old
        def convert(row, adapt=False):
            return tuple(json_value(v) if adapt and i in json_cols else
                         json.loads(v) if i in json_cols and v is not None else
                         flag(v) if i in flags else v for i, v in enumerate(row))
        placeholders = ",".join(["%s"] * len(columns.split(",")))
        with target.cursor() as cur:
            cur.executemany("INSERT INTO " + new + " VALUES (" + placeholders + ")",
                            (convert(row, True) for row in source.execute(query)))
        # Explicitly reconcile typed values, including nested JSON, not just counts.
        # JSON key order is irrelevant; canonicalize dictionaries recursively.
        def stable(row):
            return [json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",",":"))
                    if i in json_cols else v for i, v in enumerate(row)]
        expected = fingerprint(stable(convert(row)) for row in source.execute(query))
        with target.cursor(name="domain_verify_" + new) as cur:
            cur.execute("SELECT * FROM " + new)
            actual = fingerprint(stable(row) for row in cur)
        if actual != expected:
            raise RuntimeError("Typed domain reconciliation failed")
        result[new] = actual[0]
    return result


class DomainRepository:
    """Candidate operations; authorization stays in existing service layer."""
    def __init__(self, case_repository):
        self.repo = case_repository

    def user(self, uid):
        with self.repo.transaction() as c:
            row = c.execute("SELECT name,username,role,extra FROM users WHERE id=%s", (uid,)).fetchone()
            return None if row is None else {**row[3], "name":row[0], "username":row[1], "role":row[2]}

    def consume_code_digest(self, digest, now, expected_uid=None):
        with self.repo.transaction() as c:
            row = c.execute("""DELETE FROM web_codes WHERE digest=%s AND expires >= %s
                AND (%s::bigint IS NULL OR uid=%s) RETURNING uid""",
                (digest, now, expected_uid, expected_uid)).fetchone()
            return None if row is None else row[0]

    def consume_grant_digest(self, digest, uid, now):
        with self.repo.transaction() as c:
            return c.execute("""DELETE FROM remember_grants
                WHERE digest=%s AND uid=%s AND expires>%s RETURNING uid""",
                (digest,uid,now)).fetchone() is not None

    def list_entries(self, list_id, *, limit=50, before=None):
        if type(limit) is not int or not 1<=limit<=100:
            raise ValueError("Invalid page limit")
        if before is not None and (not isinstance(before,(list,tuple)) or len(before)!=2
                                   or not all(isinstance(v,str) for v in before)):
            raise ValueError("Invalid cursor")
        where = "list_id=%s"
        args = [list_id]
        if before is not None:
            where += " AND (updated_at_raw,id)<(%s,%s)"
            args.extend(before)
        with self.repo.transaction() as c:
            rows = c.execute("SELECT id,values_json,updated_by,updated_at_raw FROM smart_list_entries WHERE "
                + where + " ORDER BY updated_at_raw DESC,id DESC LIMIT %s", (*args,limit+1)).fetchall()
        more = len(rows)>limit
        rows = rows[:limit]
        return {"items":[dict(zip(("id","values","updated_by","updated_at"),row)) for row in rows],
                "next_cursor":[rows[-1][3],rows[-1][0]] if more else None}

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def issue_code(self, uid, *, now=None):
        """Serialize code issuance per account; only the digest is persisted."""
        now = int(time.time()) if now is None else int(now)
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        with self.repo.transaction() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                      ("web-code:" + str(uid),))
            c.execute("DELETE FROM web_codes WHERE expires<%s OR uid=%s",(now,uid))
            for _ in range(8):
                token = "".join(secrets.choice(alphabet) for _ in range(10))
                row = c.execute("""INSERT INTO web_codes(digest,uid,expires)
                    VALUES (%s,%s,%s) ON CONFLICT(digest) DO NOTHING RETURNING uid""",
                    (self._digest(token),uid,now+300)).fetchone()
                if row:
                    return token
            raise RuntimeError("Code issuance failed")

    def consume_code(self, code, expected_uid=None, *, now=None):
        if not isinstance(code,str) or len(code)>64:
            return None
        code = code.strip()
        if len(code)!=32:
            code = code.replace("-","").replace(" ","").upper()
            if len(code)!=10 or any(c not in "ABCDEFGHJKLMNPQRSTUVWXYZ23456789" for c in code):
                return None
        now = int(time.time()) if now is None else int(now)
        # The legacy 32-character path uses UTF-8, including non-ASCII.
        return self.consume_code_digest(hashlib.sha256(code.encode()).hexdigest(),now,expected_uid)

    @staticmethod
    def _valid_grant(token):
        return isinstance(token,str) and len(token)==43 and token.isascii() and all(
            ch.isalnum() or ch in "-_" for ch in token)

    def issue_grant(self, uid, *, now=None):
        now = int(time.time()) if now is None else int(now)
        token = secrets.token_urlsafe(32)
        with self.repo.transaction() as c:
            c.execute("DELETE FROM remember_grants WHERE expires<=%s",(now,))
            c.execute("INSERT INTO remember_grants(digest,uid,expires) VALUES (%s,%s,%s)",
                      (self._digest(token),uid,now+30*24*60*60))
        return token

    def active_grant(self, uid, token, *, now=None):
        if not self._valid_grant(token):
            return False
        now = int(time.time()) if now is None else int(now)
        with self.repo.transaction() as c:
            return c.execute("SELECT 1 FROM remember_grants WHERE digest=%s AND uid=%s AND expires>%s",
                             (self._digest(token),uid,now)).fetchone() is not None

    def consume_grant(self, uid, token, *, now=None):
        if not self._valid_grant(token):
            return False
        now = int(time.time()) if now is None else int(now)
        return self.consume_grant_digest(self._digest(token),uid,now)

    def revoke_grant(self, uid, token):
        if self._valid_grant(token):
            with self.repo.transaction() as c:
                c.execute("DELETE FROM remember_grants WHERE digest=%s AND uid=%s",
                          (self._digest(token),uid))

    def track_code_message(self, chat_id, message_id, *, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.repo.transaction() as c:
            c.execute("""INSERT INTO web_code_messages(chat_id,message_id,expires)
                VALUES (%s,%s,%s) ON CONFLICT(chat_id,message_id)
                DO UPDATE SET expires=excluded.expires""",(chat_id,message_id,now+300))

    def due_code_messages(self, *, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.repo.transaction() as c:
            c.execute("DELETE FROM web_codes WHERE expires<%s",(now,))
            c.execute("DELETE FROM web_code_messages WHERE expires<%s",(now-47*3600,))
            return c.execute("""SELECT chat_id,message_id FROM web_code_messages
                WHERE expires<=%s ORDER BY expires,chat_id,message_id LIMIT 100""",(now,)).fetchall()

    def forget_code_message(self, chat_id, message_id):
        with self.repo.transaction() as c:
            c.execute("DELETE FROM web_code_messages WHERE chat_id=%s AND message_id=%s",
                      (chat_id,message_id))
