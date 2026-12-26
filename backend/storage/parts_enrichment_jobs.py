"""Restart-safe interactive enrichment queue; does not create or mutate parts."""
from __future__ import annotations
import hashlib
import json
import logging
import time
import uuid
from contextvars import copy_context
from threading import Event, Thread
from backend.storage.db import has_table,read_conn,write_tx

log=logging.getLogger(__name__)
LEASE=120
SCHEMA=(
    """CREATE TABLE IF NOT EXISTS parts_enrichment_jobs (
    id TEXT PRIMARY KEY, actor TEXT NOT NULL, fingerprint TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL,
    progress TEXT NOT NULL, result TEXT NOT NULL, error TEXT NOT NULL,
    lease TEXT NOT NULL, lease_until REAL NOT NULL, attempts INTEGER NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_parts_enrich_queue ON parts_enrichment_jobs(status,created)",
    "CREATE INDEX IF NOT EXISTS idx_parts_enrich_actor ON parts_enrichment_jobs(actor,status)",
)
FIELDS=("part_number","name","manufacturer","category","equipment_type","related_context","notes","source_urls")
LIMITS={"part_number":80,"name":160,"manufacturer":80,"category":30,"equipment_type":30,"related_context":500,"notes":2400,"source_urls":4096}


def schema(db):
    for s in SCHEMA:
        db.execute(s)


def create(actor,body):
    if not isinstance(body,dict) or not actor:
        raise ValueError("Invalid enrichment request")
    payload={k:str(body.get(k) or "").strip()[:LIMITS[k]] for k in FIELDS}
    if not any(payload[k] for k in ("part_number","name","notes","related_context","source_urls")):
        raise ValueError("Enter part information or source links")
    raw=json.dumps(payload,sort_keys=True)
    fp=hashlib.sha256(raw.encode()).hexdigest()
    now=time.time()
    with write_tx() as db:
        schema(db)
        db.execute("DELETE FROM parts_enrichment_jobs WHERE updated<? AND status IN ('complete','failed','cancelled')",(now-86400,))
        row=db.execute("SELECT id,fingerprint FROM parts_enrichment_jobs WHERE actor=? AND status IN ('queued','running')",(actor,)).fetchone()
        if row:
            if row["fingerprint"]==fp:
                return row["id"]
            raise ValueError("Another part search is already active")
        if db.execute("SELECT COUNT(*) FROM parts_enrichment_jobs WHERE status IN ('queued','running')").fetchone()[0]>=20:
            raise ValueError("Search queue is busy")
        ident=uuid.uuid4().hex
        db.execute("INSERT INTO parts_enrichment_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (ident,actor,fp,raw,"queued","queued","{}","{}","","",0,0,now,now))
    return ident


def get(actor,ident):
    with read_conn() as db:
        if not has_table(db,"parts_enrichment_jobs"):
            return None
        row=db.execute("SELECT * FROM parts_enrichment_jobs WHERE id=? AND actor=?",(ident,actor)).fetchone()
        if not row:
            return None
        return {"id":row["id"],"status":row["status"],"stage":row["stage"],"progress":json.loads(row["progress"]),
                "result":json.loads(row["result"]) if row["status"]=="complete" else None,"error":row["error"]}


def cancel(actor,ident):
    with write_tx() as db:
        schema(db)
        db.execute("UPDATE parts_enrichment_jobs SET status='cancelled',stage='cancelled',updated=? WHERE id=? AND actor=? AND status IN ('queued','running')",(time.time(),ident,actor))
    return get(actor,ident)


def claim():
    now=time.time()
    lease=uuid.uuid4().hex
    with write_tx() as db:
        schema(db)
        db.execute("UPDATE parts_enrichment_jobs SET status='failed',error='Search interrupted repeatedly',updated=? WHERE status='running' AND lease_until<=? AND attempts>=3",(now,now))
        if db.execute("SELECT COUNT(*) FROM parts_enrichment_jobs WHERE status='running' AND lease_until>?",(now,)).fetchone()[0]>=2:
            return None
        row=db.execute("SELECT id,payload FROM parts_enrichment_jobs WHERE status='queued' OR (status='running' AND lease_until<=? AND attempts<3) ORDER BY created LIMIT 1",(now,)).fetchone()
        if not row:
            return None
        db.execute("UPDATE parts_enrichment_jobs SET status='running',stage='discovery',progress='{}',lease=?,lease_until=?,attempts=attempts+1,updated=? WHERE id=?",(lease,now+LEASE,now,row["id"]))
        return row["id"],lease,json.loads(row["payload"])


def advance(ident,lease,stage,data=None):
    now=time.time()
    with write_tx() as db:
        result=db.execute("UPDATE parts_enrichment_jobs SET stage=?,progress=?,lease_until=?,updated=? WHERE id=? AND lease=? AND status='running'",(stage,json.dumps(data or {}),now+LEASE,now,ident,lease))
        if not result.rowcount:
            raise InterruptedError("Search cancelled or lease lost")


def process(task,ai_fn):
    from backend.ai.parts_ai_lookup import enrich_part_with_ai
    ident,lease,payload=task
    done=Event()
    def beat():
        while not done.wait(20):
            try:
                with write_tx() as db:
                    db.execute("UPDATE parts_enrichment_jobs SET lease_until=?,updated=? WHERE id=? AND lease=? AND status='running'",(time.time()+LEASE,time.time(),ident,lease))
            except Exception:
                log.warning("Part search heartbeat failed")
    Thread(target=copy_context().run,args=(beat,),daemon=True).start()
    try:
        result=enrich_part_with_ai(**payload,ai_fn=ai_fn,progress_fn=lambda stage,data=None:advance(ident,lease,stage,data))
        with write_tx() as db:
            db.execute("UPDATE parts_enrichment_jobs SET status='complete',stage='complete',result=?,updated=?,lease_until=0 WHERE id=? AND lease=? AND status='running'",(json.dumps(result),time.time(),ident,lease))
    except InterruptedError:
        pass
    except Exception:
        log.exception("Interactive parts enrichment failed")
        with write_tx() as db:
            db.execute("UPDATE parts_enrichment_jobs SET status='failed',stage='failed',error='Part search failed. Retry or enter details manually.',updated=?,lease_until=0 WHERE id=? AND lease=? AND status='running'",(time.time(),ident,lease))
    finally:
        done.set()


def run_once(ai_fn):
    """True when a search was done, so the next one can start right away."""
    task=claim()
    if task:
        process(task,ai_fn)
    return bool(task)


def run_worker(ai_fn):
    while True:
        try:
            if run_once(ai_fn):
                continue
        except Exception:
            log.exception("Part enrichment worker failed")
        time.sleep(1)
