"""Bounded durable catalog maintenance. No paid discovery or automatic deletion.

A single leased part is checked at a time. Persisted daily cap and leases
survive process restarts. Direct supplier observations never replace manual
catalog data. Explicit refresh remains the authority for current displayed prices.
"""
from datetime import datetime,timezone
import logging
import os
import time
import uuid
from backend.storage.db import write_tx

log=logging.getLogger(__name__)
SCHEMA=(
    """CREATE TABLE IF NOT EXISTS parts_maintenance_state (
       part_id TEXT PRIMARY KEY, next_check INTEGER NOT NULL, lease_until INTEGER NOT NULL,
       lease TEXT NOT NULL, status TEXT NOT NULL, checked_at INTEGER NOT NULL,
       FOREIGN KEY(part_id) REFERENCES parts_manual_items(id) ON DELETE CASCADE)""",
    "CREATE TABLE IF NOT EXISTS parts_maintenance_daily (day TEXT PRIMARY KEY, jobs INTEGER NOT NULL)",
)


def claim():
    from backend.storage import parts_manual_store
    parts_manual_store.init()
    now=int(time.time())
    day=datetime.now(timezone.utc).date().isoformat()
    cap=max(0,min(25,int(os.getenv("PARTS_MAINTENANCE_DAILY_LIMIT","5"))))
    lease=uuid.uuid4().hex
    with write_tx() as db:
        for stmt in SCHEMA:
            db.execute(stmt)
        db.execute("DELETE FROM parts_maintenance_daily WHERE day<?",((datetime.now(timezone.utc).date()).isoformat(),))
        db.execute("INSERT INTO parts_maintenance_daily VALUES(?,0) ON CONFLICT(day) DO NOTHING",(day,))
        if db.execute("SELECT jobs FROM parts_maintenance_daily WHERE day=?",(day,)).fetchone()[0]>=cap:
            return None
        if db.execute("SELECT 1 FROM parts_maintenance_state WHERE lease_until>?",(now,)).fetchone():
            return None
        row=db.execute("""SELECT p.id FROM parts_manual_items p LEFT JOIN parts_maintenance_state s ON s.part_id=p.id
              WHERE length(p.part_number_norm)>=4 AND COALESCE(s.next_check,0)<=? AND COALESCE(s.lease_until,0)<=?
              ORDER BY COALESCE(s.checked_at,0),p.id LIMIT 1""",(now,now)).fetchone()
        if not row:
            return None
        pid=row[0]
        db.execute("""INSERT INTO parts_maintenance_state VALUES(?,?,?,?,?,?)
          ON CONFLICT(part_id) DO UPDATE SET lease_until=excluded.lease_until,lease=excluded.lease,status='checking'""",
                   (pid,now,now+300,lease,"checking",0))
        db.execute("UPDATE parts_maintenance_daily SET jobs=jobs+1 WHERE day=?",(day,))
        return pid,lease


def finish(pid,lease,status):
    now=int(time.time())
    next_check=now+(86400 if status in ("error","unreachable","needs_photo","no_verified_offer") else 7*86400)
    with write_tx() as db:
        db.execute("UPDATE parts_maintenance_state SET next_check=?,lease_until=0,lease='',status=?,checked_at=? WHERE part_id=? AND lease=?",
                   (next_check,status,now,pid,lease))


def check_part(pid):
    from backend.storage import parts_manual_store as parts, parts_visual_store as registry, parts_intelligence_store as intelligence
    from backend.ai import parts_intelligence,parts_visual_search as visual
    item=parts.get_part(pid)
    if not item:
        return "removed"
    pn,name,mfg=item["part_number"],item["name"],item["manufacturer"]
    urls=[s["url"] for s in item.get("sources",[]) if s.get("url")]
    gallery=registry.get_gallery(pn,name,mfg) or []
    # Check only source-matched automated images; do not modify manual uploads.
    visible=[p for p in gallery if p.get("image_url") and not p.get("asset_id")]
    failures=0
    for p in visible[:2]:
        try:
            visual.prepare_image(p["image_url"])
        except (OSError,ValueError):
            failures+=1
    rows=parts_intelligence.collect(pn,name,mfg,(),urls)
    quotes=parts_intelligence.offers(rows)
    refs=parts_intelligence.cross_references(pn,rows)
    latest=parts.get_part(pid)
    if not latest or any(latest.get(k)!=item.get(k) for k in ("part_number","name","manufacturer")):
        return "changed"
    intelligence.record_evidence(pn,name,mfg,quotes,refs)
    if failures:
        return "unreachable"
    if not gallery and not item.get("photos"):
        return "needs_photo"
    if not quotes:
        return "no_verified_offer"
    return "ok"


def enabled():
    return os.getenv("PARTS_ENGINE_MAINTENANCE","").lower() in ("1","true","yes")


def run_once():
    task=None
    try:
        task=claim()
        if task:
            pid,lease=task
            started=time.monotonic()
            status=check_part(pid)
            finish(pid,lease,status)
            from backend.storage.parts_intelligence_store import event
            event("maintenance",status,int((time.monotonic()-started)*1000),1)
    except Exception:
        log.exception("Parts catalog maintenance check failed")
        if task:
            try:
                finish(task[0],task[1],"error")
            except Exception:
                pass


def run_worker():
    if not enabled():
        return
    time.sleep(30)
    while True:
        run_once()
        time.sleep(60)
