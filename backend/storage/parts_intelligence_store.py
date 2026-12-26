"""Additive SQLite evidence, bounded cache, feedback and diagnostics storage."""
from __future__ import annotations
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from backend.storage.db import has_table, read_conn, write_tx

log=logging.getLogger(__name__)
SCHEMA=(
    "CREATE TABLE IF NOT EXISTS parts_search_cache (key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS parts_confirmed_details (identity TEXT PRIMARY KEY, fields TEXT NOT NULL, actor TEXT NOT NULL, updated INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS parts_image_fingerprints (identity TEXT NOT NULL, image_url TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(identity,image_url))",
    "CREATE TABLE IF NOT EXISTS parts_correction_log (id INTEGER PRIMARY KEY, part_id TEXT NOT NULL, actor TEXT NOT NULL, changes TEXT NOT NULL, created INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS parts_benchmark_runs (run_id TEXT PRIMARY KEY, status TEXT NOT NULL, results TEXT NOT NULL, updated INTEGER NOT NULL)",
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
            db.execute("INSERT INTO parts_search_cache VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload,expires=excluded.expires",(key(namespace,value),raw,now+ttl))
            db.execute("DELETE FROM parts_search_cache WHERE key IN (SELECT key FROM parts_search_cache ORDER BY expires DESC LIMIT 1000000 OFFSET 3000)")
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
                db.execute("INSERT INTO parts_price_history VALUES(?,?,?,?,?,?) ON CONFLICT(identity,source,day) DO UPDATE SET observed_at=excluded.observed_at,price=excluded.price,payload=excluded.payload",
                           (ident,q["source"],day,q["observed_at"],q["price_num"],json.dumps(q)))
            for r in refs:
                db.execute("INSERT INTO parts_cross_reference_evidence VALUES(?,?,?,?) ON CONFLICT(identity,code,source_url) DO UPDATE SET payload=excluded.payload",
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


def feedback(pn,name,manufacturer,image_url,decision,actor,digest=""):
    if decision not in ("approved","rejected"):
        raise ValueError("Invalid image feedback")
    from backend.ai.parts_providers import public_https
    if not public_https(image_url):
        raise ValueError("Invalid image URL")
    with write_tx() as db:
        schema(db)
        db.execute("INSERT INTO parts_image_feedback VALUES(?,?,?,?,?) ON CONFLICT(identity,image_url) DO UPDATE SET decision=excluded.decision,actor=excluded.actor,created=excluded.created",
                   (identity(pn,name,manufacturer),image_url,decision,str(actor),int(time.time())))
        if digest:
            db.execute("INSERT INTO parts_image_fingerprints VALUES(?,?,?) ON CONFLICT(identity,image_url) DO UPDATE SET digest=excluded.digest",(identity(pn,name,manufacturer),image_url,digest))


def rejected(pn,name,manufacturer):
    try:
        with read_conn() as db:
            return {r[0] for r in db.execute("SELECT image_url FROM parts_image_feedback WHERE identity=? AND decision='rejected'",(identity(pn,name,manufacturer),))}
    except Exception:
        return set()


def rejected_digests(pn,name,manufacturer):
    try:
        with read_conn() as db:
            return {r[0] for r in db.execute("""SELECT f.digest FROM parts_image_fingerprints f
                    JOIN parts_image_feedback i ON i.identity=f.identity AND i.image_url=f.image_url
                    WHERE f.identity=? AND i.decision='rejected'""",(identity(pn,name,manufacturer),))}
    except Exception:
        return set()


def record_correction(before,after,actor):
    fields=("part_number","name","manufacturer","category","oem_numbers","specs","compatibility","summary","location")
    changes={k:{"before":before.get(k),"after":after.get(k)} for k in fields if before.get(k)!=after.get(k)}
    if not changes:
        return
    try:
        with write_tx() as db:
            schema(db)
            db.execute("INSERT INTO parts_correction_log(part_id,actor,changes,created) VALUES(?,?,?,?)",
                       (after["id"],str(actor),json.dumps(changes),int(time.time())))
    except Exception:
        log.warning("Part correction audit unavailable")


def confirm_details(item,actor,fields):
    allowed=("specs","compatibility","location","summary","how_it_works","symptoms","checks","recommended_action")
    if not isinstance(fields,list) or not fields or any(k not in allowed for k in fields):
        raise ValueError("Select supported technical fields")
    ident=identity(item["part_number"],item["name"],item["manufacturer"])
    with write_tx() as db:
        schema(db)
        row=db.execute("SELECT fields FROM parts_confirmed_details WHERE identity=?",(ident,)).fetchone()
        values=json.loads(row[0]) if row else {}
        values.update({k:item[k] for k in fields if k in item})
        db.execute("INSERT INTO parts_confirmed_details VALUES(?,?,?,?) ON CONFLICT(identity) DO UPDATE SET fields=excluded.fields,actor=excluded.actor,updated=excluded.updated",(ident,json.dumps(values),str(actor),int(time.time())))


def confirmed_details(pn,name,manufacturer):
    try:
        with read_conn() as db:
            row=db.execute("SELECT fields FROM parts_confirmed_details WHERE identity=?",(identity(pn,name,manufacturer),)).fetchone()
            return json.loads(row[0]) if row else {}
    except Exception:
        return {}


def diagnostics():
    result={"events":[],"daily_requests":0,"cache_entries":0,"feedback":[],"maintenance":[],"corrections":0,"benchmark":None,"enrichment_jobs":[],"optional_usage":[],"confirmed_details":0}
    try:
        with read_conn() as db:
            names=("parts_engine_events","parts_provider_usage","parts_optional_usage","parts_confirmed_details","parts_search_cache","parts_image_feedback","parts_maintenance_state","parts_correction_log","parts_enrichment_jobs","parts_benchmark_runs")
            tables={name for name in names if has_table(db,name)}
            if "parts_engine_events" in tables:
                result["events"]=[dict(r) for r in db.execute("SELECT kind,status,COUNT(*) AS requests,ROUND(AVG(duration_ms)) AS avg_ms,SUM(count) AS results FROM parts_engine_events WHERE created>? GROUP BY kind,status",(int(time.time())-86400,))]
            if "parts_provider_usage" in tables:
                row=db.execute("SELECT requests FROM parts_provider_usage WHERE day=?",(datetime.now(timezone.utc).date().isoformat(),)).fetchone()
                result["daily_requests"]=int(row[0]) if row else 0
            if "parts_optional_usage" in tables:
                result["optional_usage"]=[dict(r) for r in db.execute("SELECT provider,requests FROM parts_optional_usage WHERE day=?",(datetime.now(timezone.utc).date().isoformat(),))]
            if "parts_confirmed_details" in tables:
                result["confirmed_details"]=db.execute("SELECT COUNT(*) FROM parts_confirmed_details").fetchone()[0]
            if "parts_search_cache" in tables:
                result["cache_entries"]=db.execute("SELECT COUNT(*) FROM parts_search_cache WHERE expires>?",(int(time.time()),)).fetchone()[0]
            if "parts_image_feedback" in tables:
                result["feedback"]=[dict(r) for r in db.execute("SELECT decision,COUNT(*) AS count FROM parts_image_feedback GROUP BY decision")]
            if "parts_maintenance_state" in tables:
                result["maintenance"]=[dict(r) for r in db.execute("SELECT status,COUNT(*) AS count FROM parts_maintenance_state GROUP BY status")]
            if "parts_correction_log" in tables:
                result["corrections"]=db.execute("SELECT COUNT(*) FROM parts_correction_log").fetchone()[0]
            if "parts_enrichment_jobs" in tables:
                result["enrichment_jobs"]=[dict(r) for r in db.execute("SELECT status,COUNT(*) AS count FROM parts_enrichment_jobs GROUP BY status")]
            if "parts_benchmark_runs" in tables:
                row=db.execute("SELECT run_id,status,results,updated FROM parts_benchmark_runs ORDER BY updated DESC LIMIT 1").fetchone()
                if row:
                    result["benchmark"]={"run_id":row["run_id"],"status":row["status"],"results":json.loads(row["results"]),"updated":row["updated"]}
    except Exception:
        log.warning("Parts diagnostics read unavailable")
    return result


def reserve_optional(provider):
    import os
    if provider not in ("brave","brightdata","browser"):
        return False
    try:
        cap=max(0,min(1000,int(os.getenv("PARTS_"+provider.upper()+"_DAILY_LIMIT","25"))))
        day=datetime.now(timezone.utc).date().isoformat()
        with write_tx() as db:
            schema(db)
            db.execute("INSERT INTO parts_optional_usage VALUES(?,?,0) ON CONFLICT DO NOTHING",(provider,day))
            return db.execute("UPDATE parts_optional_usage SET requests=requests+1 WHERE provider=? AND day=? AND requests<?",(provider,day,cap)).rowcount==1
    except Exception:
        return False
