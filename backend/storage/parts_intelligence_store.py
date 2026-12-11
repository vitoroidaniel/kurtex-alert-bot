"""Additive SQLite evidence, bounded cache, feedback and diagnostics storage."""
from __future__ import annotations
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from backend.storage.db import read_conn, write_tx

log=logging.getLogger(__name__)
SCHEMA=(
    "CREATE TABLE IF NOT EXISTS parts_search_cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS parts_optional_usage (provider TEXT NOT NULL, day TEXT NOT NULL, requests INTEGER NOT NULL, PRIMARY KEY(provider,day))",
    "CREATE TABLE IF NOT EXISTS parts_engine_events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL, duration_ms INTEGER NOT NULL, count INTEGER NOT NULL, created INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_parts_engine_events_created ON parts_engine_events(created)",
    """CREATE TABLE IF NOT EXISTS parts_price_history (identity TEXT NOT NULL, source TEXT NOT NULL, day TEXT NOT NULL, observed_at TEXT NOT NULL, price REAL NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(identity,source,day))""",
    """CREATE TABLE IF NOT EXISTS parts_cross_reference_evidence (identity TEXT NOT NULL, code TEXT NOT NULL, source_url TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(identity,code,source_url))""",
    """CREATE TABLE IF NOT EXISTS parts_image_feedback (identity TEXT NOT NULL, image_url TEXT NOT NULL, decision TEXT NOT NULL, actor TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(identity,image_url))""",
)


def schema(db):
    for stmt in SCHEMA:
        db.execute(stmt)


def key(namespace,value):
    return hashlib.sha256(json.dumps([namespace,value],sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()


def cache_get(namespace,value):
    try:
        with read_conn() as db:
            row=db.execute("SELECT payload FROM parts_search_cache WHERE key=? AND expires>?",(key(namespace,value),int(time.time()))).fetchone()
        return json.loads(row[0]) if row else None
    except Exception:
        return None


def cache_put(namespace,value,payload,ttl=21600):
    try:
        raw=json.dumps(payload,separators=(",",":"))
        if len(raw)>1_000_000:
            return
        now=int(time.time())
        with write_tx() as db:
            schema(db)
            db.execute("DELETE FROM parts_search_cache WHERE expires<=?",(now,))
            db.execute("INSERT OR REPLACE INTO parts_search_cache VALUES(?,?,?)",(key(namespace,value),raw,now+ttl))
            db.execute("DELETE FROM parts_search_cache WHERE key IN (SELECT key FROM parts_search_cache ORDER BY expires DESC LIMIT -1 OFFSET 3000)")
    except Exception:
        log.debug("Parts cache write unavailable")


def event(kind,status,duration_ms=0,count=0):
    try:
        now=int(time.time())
        with write_tx() as db:
            schema(db)
            db.execute("INSERT INTO parts_engine_events(kind,status,duration_ms,count,created) VALUES(?,?,?,?,?)",
                       (str(kind)[:40],str(status)[:40],max(0,int(duration_ms)),max(0,int(count)),now))
            db.execute("DELETE FROM parts_engine_events WHERE created<?",(now-30*86400,))
    except Exception:
        log.debug("Parts diagnostics unavailable")


def identity(pn,name,manufacturer):
    from backend.storage.parts_visual_store import identity_key
    return identity_key(pn,name,manufacturer)


def record_evidence(pn,name,manufacturer,quotes,refs):
    ident=identity(pn,name,manufacturer)
    try:
        with write_tx() as db:
            schema(db)
            for q in quotes:
                day=q["observed_at"][:10]
                db.execute("INSERT OR REPLACE INTO parts_price_history VALUES(?,?,?,?,?,?)",
                           (ident,q["source"],day,q["observed_at"],q["price_num"],json.dumps(q)))
            for r in refs:
                db.execute("INSERT OR REPLACE INTO parts_cross_reference_evidence VALUES(?,?,?,?)",
                           (ident,r["part_number"],r["source_url"],json.dumps(r)))
    except Exception:
        log.warning("Parts evidence persistence unavailable")


def evidence(pn,name,manufacturer):
    ident=identity(pn,name,manufacturer)
    try:
        with read_conn() as db:
            rows=db.execute("SELECT payload FROM parts_price_history WHERE identity=? ORDER BY day DESC LIMIT 180",(ident,)).fetchall()
            refs=db.execute("SELECT payload FROM parts_cross_reference_evidence WHERE identity=? LIMIT 100",(ident,)).fetchall()
        return {"price_history":[json.loads(r[0]) for r in rows],"cross_references":[json.loads(r[0]) for r in refs]}
    except Exception:
        return {"price_history":[],"cross_references":[]}


def feedback(pn,name,manufacturer,image_url,decision,actor):
    if decision not in ("approved","rejected"):
        raise ValueError("Invalid image feedback")
    from backend.ai.parts_providers import public_https
    if not public_https(image_url):
        raise ValueError("Invalid image URL")
    with write_tx() as db:
        schema(db)
        db.execute("INSERT OR REPLACE INTO parts_image_feedback VALUES(?,?,?,?,?)",
                   (identity(pn,name,manufacturer),image_url,decision,str(actor),int(time.time())))


def rejected(pn,name,manufacturer):
    try:
        with read_conn() as db:
            return {r[0] for r in db.execute("SELECT image_url FROM parts_image_feedback WHERE identity=? AND decision='rejected'",(identity(pn,name,manufacturer),))}
    except Exception:
        return set()


def diagnostics():
    result={"events":[],"daily_requests":0,"cache_entries":0,"feedback":[],"maintenance":[]}
    try:
        with read_conn() as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "parts_engine_events" in tables:
                result["events"]=[dict(r) for r in db.execute("SELECT kind,status,COUNT(*) AS requests,ROUND(AVG(duration_ms)) AS avg_ms,SUM(count) AS results FROM parts_engine_events WHERE created>? GROUP BY kind,status",(int(time.time())-86400,))]
            if "parts_provider_usage" in tables:
                row=db.execute("SELECT requests FROM parts_provider_usage WHERE day=?",(datetime.now(timezone.utc).date().isoformat(),)).fetchone()
                result["daily_requests"]=int(row[0]) if row else 0
            if "parts_search_cache" in tables:
                result["cache_entries"]=db.execute("SELECT COUNT(*) FROM parts_search_cache WHERE expires>?",(int(time.time()),)).fetchone()[0]
            if "parts_image_feedback" in tables:
                result["feedback"]=[dict(r) for r in db.execute("SELECT decision,COUNT(*) AS count FROM parts_image_feedback GROUP BY decision")]
            if "parts_maintenance_state" in tables:
                result["maintenance"]=[dict(r) for r in db.execute("SELECT status,COUNT(*) AS count FROM parts_maintenance_state GROUP BY status")]
    except Exception:
        log.warning("Parts diagnostics read unavailable")
    return result


def reserve_optional(provider):
    import os
    if provider not in ("brave","brightdata"):
        return False
    try:
        cap=max(0,min(1000,int(os.getenv("PARTS_"+provider.upper()+"_DAILY_LIMIT","25"))))
        day=datetime.now(timezone.utc).date().isoformat()
        with write_tx() as db:
            schema(db)
            db.execute("INSERT OR IGNORE INTO parts_optional_usage VALUES(?,?,0)",(provider,day))
            return db.execute("UPDATE parts_optional_usage SET requests=requests+1 WHERE provider=? AND day=? AND requests<?",(provider,day,cap)).rowcount==1
    except Exception:
        return False
