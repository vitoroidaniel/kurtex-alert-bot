"""Persistent Parts Manual import queue. Browser-independent, SQLite-leased worker."""
import json
import logging
import threading
import time
import uuid

from backend.storage.db import read_conn, write_tx
from backend.storage import parts_manual_store as parts

log = logging.getLogger(__name__)
LEASE = 45
_guard = threading.Lock()
_worker = None

def init():
    parts.init()
    with write_tx() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS parts_import_jobs (
            id TEXT PRIMARY KEY, actor_id TEXT NOT NULL, actor_name TEXT NOT NULL,
            source_name TEXT NOT NULL, token TEXT NOT NULL, status TEXT NOT NULL,
            items TEXT NOT NULL, results TEXT NOT NULL DEFAULT '[]',
            skipped INTEGER NOT NULL DEFAULT 0, stop INTEGER NOT NULL DEFAULT 0,
            started REAL NOT NULL, updated REAL NOT NULL, lease TEXT NOT NULL DEFAULT '',
            lease_until REAL NOT NULL DEFAULT 0, current TEXT NOT NULL DEFAULT '')""")

def public(row):
    if not row:
        return None
    items, results = json.loads(row["items"]), json.loads(row["results"])
    return dict(id=row["id"], source_name=row["source_name"], status=row["status"],
                total=len(items), processed=len(results), imported=sum(r["status"]=="imported" for r in results),
                duplicates=row["skipped"]+sum(r["status"]=="duplicate" for r in results),
                failed=sum(r["status"]=="failed" for r in results), current=row["current"],
                started_at=row["started"], updated_at=row["updated"], stopping=bool(row["stop"]),
                results=results)

def latest(actor_id):
    init()
    with read_conn() as db:
        return public(db.execute("SELECT * FROM parts_import_jobs WHERE actor_id=? ORDER BY started DESC LIMIT 1",(actor_id,)).fetchone())

def create(actor_id, actor_name, source_name, items, skipped=0):
    init()
    if not items or len(items)>5000:
        raise ValueError("Select between 1 and 5000 new parts")
    now=time.time()
    ident,token=uuid.uuid4().hex,uuid.uuid4().hex
    with write_tx() as db:
        active=db.execute("SELECT * FROM parts_import_jobs WHERE status IN ('queued','running') LIMIT 1").fetchone()
        if active:
            raise ValueError("An import is already in progress")
        lock=db.execute("SELECT updated_at FROM parts_manual_import_lock WHERE id=1").fetchone()
        if lock and now-float(lock["updated_at"])<=parts.IMPORT_LOCK_TTL_SECS:
            raise ValueError("An import is already in progress")
        db.execute("""INSERT INTO parts_manual_import_lock(id,lock_token,actor_id,actor_name,source_name,total,processed,imported,started_at,updated_at)
            VALUES(1,?,?,?,?,?,0,0,?,?) ON CONFLICT(id) DO UPDATE SET lock_token=excluded.lock_token,actor_id=excluded.actor_id,actor_name=excluded.actor_name,source_name=excluded.source_name,total=excluded.total,processed=0,imported=0,started_at=excluded.started_at,updated_at=excluded.updated_at""",
            (token,actor_id,actor_name,source_name,len(items),now,now))
        db.execute("INSERT INTO parts_import_jobs(id,actor_id,actor_name,source_name,token,status,items,skipped,started,updated) VALUES(?,?,?,?,?,'queued',?,?,?,?)",
                   (ident,actor_id,actor_name,source_name,token,json.dumps(items),skipped,now,now))
    return latest(actor_id)

def stop(actor_id, ident):
    init()
    with write_tx() as db:
        db.execute("UPDATE parts_import_jobs SET stop=1 WHERE id=? AND actor_id=? AND status IN ('queued','running')",(ident,actor_id))
    return latest(actor_id)

def retry(actor_id, actor_name, ident):
    init()
    with read_conn() as db:
        row=db.execute("SELECT * FROM parts_import_jobs WHERE id=? AND actor_id=? AND status IN ('complete','stopped')",(ident,actor_id)).fetchone()
    if not row:
        raise ValueError("No finished import found")
    items=json.loads(row["items"])
    failed=[items[i] for i,r in enumerate(json.loads(row["results"])) if r["status"]=="failed"]
    return create(actor_id,actor_name,"Retry failed parts",failed)

def claim():
    now=time.time()
    lease=uuid.uuid4().hex
    with write_tx() as db:
        row=db.execute("SELECT * FROM parts_import_jobs WHERE status IN ('queued','running') AND lease_until<? ORDER BY started LIMIT 1",(now,)).fetchone()
        if not row:
            return None
        lock=db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
        if lock and lock["lock_token"]!=row["token"] and now-float(lock["updated_at"])<=parts.IMPORT_LOCK_TTL_SECS:
            return None
        results=json.loads(row["results"])
        db.execute("""INSERT INTO parts_manual_import_lock(id,lock_token,actor_id,actor_name,source_name,total,processed,imported,started_at,updated_at)
            VALUES(1,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET lock_token=excluded.lock_token,actor_id=excluded.actor_id,actor_name=excluded.actor_name,source_name=excluded.source_name,total=excluded.total,processed=excluded.processed,imported=excluded.imported,started_at=excluded.started_at,updated_at=excluded.updated_at""",
            (row["token"],row["actor_id"],row["actor_name"],row["source_name"],len(json.loads(row["items"])),len(results),sum(r["status"]=="imported" for r in results),row["started"],now))
        db.execute("UPDATE parts_import_jobs SET status='running',lease=?,lease_until=?,updated=? WHERE id=?",(lease,now+LEASE,now,row["id"]))
        return row["id"],lease

def heartbeat(ident,lease,done):
    while not done.wait(10):
        try:
            now=time.time()
            with write_tx() as db:
                row=db.execute("SELECT token FROM parts_import_jobs WHERE id=? AND lease=? AND status='running'",(ident,lease)).fetchone()
                if not row:
                    return
                db.execute("UPDATE parts_import_jobs SET lease_until=?,updated=? WHERE id=? AND lease=?",(now+LEASE,now,ident,lease))
                db.execute("UPDATE parts_manual_import_lock SET updated_at=? WHERE id=1 AND lock_token=?",(now,row["token"]))
        except Exception:
            log.exception("Parts import heartbeat failed")

def process(ident,lease,ai_fn):
    from backend.ai.parts_ai_lookup import enrich_part_with_ai
    done=threading.Event()
    beat=threading.Thread(target=heartbeat,args=(ident,lease,done),daemon=True)
    beat.start()
    try:
        while True:
            with write_tx() as db:
                row=db.execute("SELECT * FROM parts_import_jobs WHERE id=? AND lease=? AND status='running'",(ident,lease)).fetchone()
                if not row:
                    return
                items,results=json.loads(row["items"]),json.loads(row["results"])
                if row["stop"] or len(results)>=len(items):
                    db.execute("UPDATE parts_import_jobs SET status=?,current='',updated=?,lease_until=0 WHERE id=? AND lease=?",("stopped" if row["stop"] and len(results)<len(items) else "complete",time.time(),ident,lease))
                    db.execute("DELETE FROM parts_manual_import_lock WHERE id=1 AND lock_token=?",(row["token"],))
                    return
                item=items[len(results)]
                db.execute("UPDATE parts_import_jobs SET current=? WHERE id=? AND lease=?",(item["part_number"],ident,lease))
            pn=item["part_number"]
            result={"part_number":pn,"status":"duplicate"}
            try:
                if not parts.find_existing_part(pn):
                    draft=enrich_part_with_ai(**{k:item.get(k,"") for k in ("part_number","name","manufacturer","equipment_type","related_context","source_urls")},ai_fn=ai_fn)["draft"]
                    if not parts.find_existing_part(draft.get("part_number") or pn):
                        # A stale lease may not write further catalog items.
                        with read_conn() as db:
                            owned=db.execute("SELECT 1 FROM parts_import_jobs WHERE id=? AND lease=? AND lease_until>?",(ident,lease,time.time())).fetchone()
                        if not owned:
                            return
                        created=parts.create_part(draft,actor_id=row["actor_id"],actor_name=row["actor_name"],import_job=(ident,lease,pn))
                        if created:
                            result={"part_number":pn,"status":"imported","name":created["name"],"id":created["id"]}
            except Exception:
                log.exception("Parts import item failed: %s",pn)
                result={"part_number":pn,"status":"failed","name":"Import failed"}
            results.append(result)
            with write_tx() as db:
                cur=db.execute("UPDATE parts_import_jobs SET results=?,updated=?,lease_until=? WHERE id=? AND lease=?",(json.dumps(results),time.time(),time.time()+LEASE,ident,lease))
                if not cur.rowcount:
                    return
                db.execute("UPDATE parts_manual_import_lock SET processed=?,imported=?,updated_at=? WHERE id=1 AND lock_token=?",(len(results),sum(r["status"]=="imported" for r in results),time.time(),row["token"]))
    finally:
        done.set()

def start_worker(ai_fn=None):
    global _worker
    with _guard:
        if _worker and _worker.is_alive():
            return
        def run():
            while True:
                try:
                    init()
                    job=claim()
                    if job:
                        process(*job,ai_fn)
                    else:
                        time.sleep(3)
                except Exception:
                    log.exception("Parts import worker error")
                    time.sleep(5)
        _worker=threading.Thread(target=run,name="parts-import-worker",daemon=True)
        _worker.start()
