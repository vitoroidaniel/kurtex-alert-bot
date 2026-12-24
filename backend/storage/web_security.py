"""Web security state. Session bearer values and login codes are never persisted here."""
import base64
from contextlib import closing, contextmanager
import hashlib
import hmac
import secrets
import sqlite3
import time
from pathlib import Path

TTL=30*86400
GRACE=48*3600
STEP_TTL=600

@contextmanager
def connect(data_dir, write=False):
    path=Path(data_dir)/"web_security.sqlite3"
    with closing(sqlite3.connect(path,timeout=5)) as conn:
        conn.row_factory=sqlite3.Row
        if write:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for sql in (
                    "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, uid INTEGER NOT NULL, client TEXT NOT NULL, created INTEGER NOT NULL, seen INTEGER NOT NULL, expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)",
                    "CREATE INDEX IF NOT EXISTS sessions_uid ON sessions(uid,expires)",
                    "CREATE TABLE IF NOT EXISTS session_parents (child_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)",
                    "CREATE INDEX IF NOT EXISTS session_parents_parent ON session_parents(parent_id)",
                    "CREATE TABLE IF NOT EXISTS limits (key TEXT PRIMARY KEY, window INTEGER NOT NULL, count INTEGER NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY,value INTEGER NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS totp (uid INTEGER PRIMARY KEY, nonce TEXT NOT NULL, enabled INTEGER NOT NULL, last_step INTEGER NOT NULL DEFAULT -1, created INTEGER NOT NULL)"
                ): conn.execute(sql)
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        else:
            yield conn

def initialize(data_dir):
    with connect(data_dir,True) as conn:
        conn.execute("INSERT OR IGNORE INTO settings VALUES('legacy_until',?)",(int(time.time())+GRACE,))

def issue(data_dir,uid,client,*,parent_id=None):
    now=int(time.time())
    token=secrets.token_urlsafe(32)
    digest=hashlib.sha256(token.encode()).hexdigest()
    with connect(data_dir,True) as conn:
        conn.execute("DELETE FROM sessions WHERE expires<?",(now-7*86400,))
        if parent_id is not None:
            parent = conn.execute("SELECT 1 FROM sessions WHERE id=? AND uid=? AND client='backend' AND revoked=0 AND expires>?", (parent_id,int(uid),now)).fetchone()
            if not parent:
                raise ValueError("Browser sign-in has expired or changed")
        conn.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,0)",(digest,int(uid),str(client)[:24],now,now,now+TTL))
        if parent_id is not None:
            conn.execute("INSERT INTO session_parents VALUES(?,?)",(digest,parent_id))
        conn.execute("DELETE FROM session_parents WHERE child_id NOT IN (SELECT id FROM sessions)")
    return token

def digest(token):
    return hashlib.sha256(str(token).encode()).hexdigest()

def valid(data_dir,uid,token,*,require_browser_link=False):
    now=int(time.time())
    if not token:
        with connect(data_dir) as conn:
            row=conn.execute("SELECT value FROM settings WHERE key='legacy_until'").fetchone()
            return bool(row and now<row[0])
    with connect(data_dir) as conn:
        row=conn.execute("""SELECT s.seen,s.client,link.child_id AS linked FROM sessions s
            LEFT JOIN session_parents link ON link.child_id=s.id
            LEFT JOIN sessions parent ON parent.id=link.parent_id
            WHERE s.id=? AND s.uid=? AND s.revoked=0 AND s.expires>?
            AND (link.child_id IS NULL OR (parent.uid=s.uid AND parent.client='backend' AND parent.revoked=0 AND parent.expires>?))""",
            (digest(token),int(uid),now,now)).fetchone()
    if not row or (require_browser_link and row["client"] in ("desktop","live-board") and not row["linked"]):
        return False
    if now-row["seen"]>=300:
        with connect(data_dir,True) as conn:
            conn.execute("UPDATE sessions SET seen=? WHERE id=? AND revoked=0",(now,digest(token)))
    return True

def valid_realtime_session(data_dir,uid,session_id):
    """Validate a signed ticket's session digest without exposing the bearer token."""
    if not isinstance(session_id,str) or len(session_id)!=64:
        return False
    now=int(time.time())
    with connect(data_dir) as conn:
        row=conn.execute("""SELECT 1 FROM sessions s
            LEFT JOIN session_parents link ON link.child_id=s.id
            LEFT JOIN sessions parent ON parent.id=link.parent_id
            WHERE s.id=? AND s.uid=? AND s.revoked=0 AND s.expires>?
            AND ((link.child_id IS NULL AND s.client NOT IN ('desktop','live-board'))
                 OR (parent.uid=s.uid AND parent.client='backend' AND parent.revoked=0 AND parent.expires>?))""",
            (session_id,int(uid),now,now)).fetchone()
    return bool(row)

def registered(data_dir,uid,token):
    return bool(token and valid(data_dir,uid,token))

def list_sessions(data_dir,uid,token):
    with connect(data_dir) as conn:
        now=int(time.time())
        rows=conn.execute("""SELECT s.id,s.client,s.created,s.seen,s.expires FROM sessions s
            LEFT JOIN session_parents link ON link.child_id=s.id
            LEFT JOIN sessions parent ON parent.id=link.parent_id
            WHERE s.uid=? AND s.revoked=0 AND s.expires>?
            AND (link.child_id IS NULL OR (parent.uid=s.uid AND parent.client='backend' AND parent.revoked=0 AND parent.expires>?))
            ORDER BY s.seen DESC LIMIT 100""",(int(uid),now,now)).fetchall()
        return [dict(row,current=row["id"]==digest(token)) for row in rows]

def revoke(data_dir,uid,session_id):
    if not isinstance(session_id,str) or len(session_id)!=64:
        return False
    with connect(data_dir,True) as conn:
        return conn.execute("UPDATE sessions SET revoked=1 WHERE id=? AND uid=? AND revoked=0",(session_id,int(uid))).rowcount==1

def list_all_sessions(data_dir):
    """Every live session of every person. Never returns a bearer token."""
    now=int(time.time())
    with connect(data_dir) as conn:
        rows=conn.execute("""SELECT s.id,s.uid,s.client,s.created,s.seen,s.expires,link.parent_id AS parent FROM sessions s
            LEFT JOIN session_parents link ON link.child_id=s.id
            LEFT JOIN sessions parent ON parent.id=link.parent_id
            WHERE s.revoked=0 AND s.expires>?
            AND (link.child_id IS NULL OR (parent.uid=s.uid AND parent.client='backend' AND parent.revoked=0 AND parent.expires>?))
            ORDER BY s.seen DESC LIMIT 5000""",(now,now)).fetchall()
        return [dict(row) for row in rows]

def family(data_dir,session_id):
    """A session and the browser sign-in it depends on. Ending either ends it."""
    with connect(data_dir) as conn:
        row=conn.execute("SELECT parent_id FROM session_parents WHERE child_id=?",(session_id,)).fetchone()
        return {session_id}|({row[0]} if row else set())

def revoke_idle(data_dir,uid,days,keep=()):
    """End the sign-ins of one person that nobody used for this many days. A
    browser sign-in counts as used while any app opened from it is."""
    now=int(time.time())
    groups={}
    for row in list_all_sessions(data_dir):
        if row["uid"]==int(uid):
            groups.setdefault(row["parent"] or row["id"],[]).append(row)
    ids=[row["id"] for rows in groups.values() if max(r["seen"] for r in rows)<now-int(days)*86400 for row in rows]
    ids=[item for item in ids if item not in set(keep)]
    with connect(data_dir,True) as conn:
        for item in ids:
            conn.execute("UPDATE sessions SET revoked=1 WHERE id=? AND uid=?",(item,int(uid)))
    return len(ids)

def revoke_user(data_dir,uid,keep=()):
    """End every session of one person, except those in keep. Returns how many ended."""
    keep=[str(item) for item in keep]
    marks=",".join("?"*len(keep)) or "''"
    with connect(data_dir,True) as conn:
        return conn.execute(f"UPDATE sessions SET revoked=1 WHERE uid=? AND revoked=0 AND id NOT IN ({marks})",(int(uid),*keep)).rowcount

def attempt(data_dir,key,limit=15,seconds=300):
    """Persistent fixed-window limiter shared by workers. Stores only hashed keys."""
    now=int(time.time()); key=digest(key)
    with connect(data_dir,True) as conn:
        conn.execute("DELETE FROM limits WHERE window<?",(now-86400,))
        row=conn.execute("SELECT window,count FROM limits WHERE key=?",(key,)).fetchone()
        if not row or now-row["window"]>=seconds:
            conn.execute("INSERT OR REPLACE INTO limits VALUES(?,?,1)",(key,now))
            return True
        if row["count"]>=limit:
            return False
        conn.execute("UPDATE limits SET count=count+1 WHERE key=?",(key,))
        return True

def secret(key,uid,nonce):
    raw=hmac.new(str(key).encode(),("kurtex-totp-v1:"+str(uid)+":"+nonce).encode(),hashlib.sha256).digest()[:20]
    return base64.b32encode(raw).decode()

def code_at(seed,step):
    raw=base64.b32decode(seed)
    result=hmac.new(raw,int(step).to_bytes(8,"big"),hashlib.sha1).digest()
    offset=result[-1]&15
    return str((int.from_bytes(result[offset:offset+4],"big")&0x7fffffff)%1000000).zfill(6)

def enrollment(data_dir,uid,key):
    nonce=secrets.token_hex(24)
    with connect(data_dir,True) as conn:
        row=conn.execute("SELECT enabled FROM totp WHERE uid=?",(int(uid),)).fetchone()
        if row and row[0]:
            raise ValueError("Authenticator already enabled.")
        conn.execute("INSERT OR REPLACE INTO totp VALUES(?,?,0,-1,?)",(int(uid),nonce,int(time.time())))
    return secret(key,uid,nonce)

def enabled(data_dir,uid):
    with connect(data_dir) as conn:
        row=conn.execute("SELECT enabled FROM totp WHERE uid=?",(int(uid),)).fetchone()
        return bool(row and row[0])

def verify(data_dir,uid,key,code,enroll=False):
    if not isinstance(code,str) or len(code)!=6 or not code.isascii() or not code.isdigit():
        return False
    if not attempt(data_dir,"totp:"+str(uid),limit=6,seconds=300):
        return False
    now=int(time.time())
    with connect(data_dir,True) as conn:
        row=conn.execute("SELECT * FROM totp WHERE uid=?",(int(uid),)).fetchone()
        if not row or (enroll and (row["enabled"] or now-row["created"]>600)) or (not enroll and not row["enabled"]):
            return False
        seed=secret(key,uid,row["nonce"])
        for step in range(now//30-1,now//30+2):
            if step>row["last_step"] and hmac.compare_digest(code,code_at(seed,step)):
                conn.execute("UPDATE totp SET enabled=1,last_step=? WHERE uid=?",(step,int(uid)))
                return True
        return False
