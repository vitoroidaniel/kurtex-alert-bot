"""Native PostgreSQL Parts Manual import jobs and fenced item completion.

Catalog insertion and result advancement share a single transaction. AI calls
execute outside database transactions. A stale or expired worker cannot commit.
"""
import json
import logging
import threading
import time
import uuid

from backend.infrastructure.postgres_parts_manual import IMPORT_LOCK_TTL_SECS
from backend.core.parts_manual_rules import clean_payload, normalize_part_number

log=logging.getLogger(__name__)
LEASE=45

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

class PostgresPartsImportJobs:
    def __init__(self,catalog,visual_registry):
        self.catalog=catalog
        self.visual_registry=visual_registry

    def latest(self,actor_id):

        with self.catalog.read_conn() as db:
            return public(db.execute("SELECT * FROM parts_import_jobs WHERE actor_id=%s ORDER BY started DESC LIMIT 1",(actor_id,)).fetchone())

    def create(self,actor_id, actor_name, source_name, items, skipped=0):

        if not items or len(items)>5000:
            raise ValueError("Select between 1 and 5000 new parts")
        now=time.time()
        ident,token=uuid.uuid4().hex,uuid.uuid4().hex
        with self.catalog.write_tx() as db:
            active=db.execute("SELECT * FROM parts_import_jobs WHERE status IN ('queued','running') LIMIT 1").fetchone()
            if active:
                raise ValueError("An import is already in progress")
            lock=db.execute("SELECT updated_at FROM parts_manual_import_lock WHERE id=1").fetchone()
            if lock and now-float(lock["updated_at"])<=IMPORT_LOCK_TTL_SECS:
                raise ValueError("An import is already in progress")
            db.execute("""INSERT INTO parts_manual_import_lock(id,lock_token,actor_id,actor_name,source_name,total,processed,imported,started_at,updated_at)
                VALUES(1,%s,%s,%s,%s,%s,0,0,%s,%s) ON CONFLICT(id) DO UPDATE SET lock_token=excluded.lock_token,actor_id=excluded.actor_id,actor_name=excluded.actor_name,source_name=excluded.source_name,total=excluded.total,processed=0,imported=0,started_at=excluded.started_at,updated_at=excluded.updated_at""",
                (token,actor_id,actor_name,source_name,len(items),now,now))
            db.execute("INSERT INTO parts_import_jobs(id,actor_id,actor_name,source_name,token,status,items,skipped,started,updated,results,stop,lease,lease_until,current) VALUES(%s,%s,%s,%s,%s,'queued',%s,%s,%s,%s,'[]',0,'',0,'')",
                       (ident,actor_id,actor_name,source_name,token,json.dumps(items),skipped,now,now))
        return self.latest(actor_id)

    def stop(self,actor_id, ident):

        with self.catalog.write_tx() as db:
            db.execute("UPDATE parts_import_jobs SET stop=1 WHERE id=%s AND actor_id=%s AND status IN ('queued','running')",(ident,actor_id))
        return self.latest(actor_id)

    def retry(self,actor_id, actor_name, ident):

        with self.catalog.read_conn() as db:
            row=db.execute("SELECT * FROM parts_import_jobs WHERE id=%s AND actor_id=%s AND status IN ('complete','stopped')",(ident,actor_id)).fetchone()
        if not row:
            raise ValueError("No finished import found")
        items=json.loads(row["items"])
        results=json.loads(row["results"])
        failed=[items[i] for i,r in enumerate(results) if r["status"]=="failed"]
        remaining=items[len(results):] if row["status"]=="stopped" else []
        return self.create(actor_id,actor_name,"Retry unfinished parts",failed+remaining)

    def claim(self,):
        now=time.time()
        lease=uuid.uuid4().hex
        with self.catalog.write_tx() as db:
            row=db.execute("SELECT * FROM parts_import_jobs WHERE status IN ('queued','running') AND lease_until<%s ORDER BY started LIMIT 1",(now,)).fetchone()
            if not row:
                return None
            lock=db.execute("SELECT * FROM parts_manual_import_lock WHERE id=1").fetchone()
            if lock and lock["lock_token"]!=row["token"] and now-float(lock["updated_at"])<=IMPORT_LOCK_TTL_SECS:
                return None
            results=json.loads(row["results"])
            db.execute("""INSERT INTO parts_manual_import_lock(id,lock_token,actor_id,actor_name,source_name,total,processed,imported,started_at,updated_at)
                VALUES(1,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET lock_token=excluded.lock_token,actor_id=excluded.actor_id,actor_name=excluded.actor_name,source_name=excluded.source_name,total=excluded.total,processed=excluded.processed,imported=excluded.imported,started_at=excluded.started_at,updated_at=excluded.updated_at""",
                (row["token"],row["actor_id"],row["actor_name"],row["source_name"],len(json.loads(row["items"])),len(results),sum(r["status"]=="imported" for r in results),row["started"],now))
            db.execute("UPDATE parts_import_jobs SET status='running',lease=%s,lease_until=%s,updated=%s WHERE id=%s",(lease,now+LEASE,now,row["id"]))
            return row["id"],lease

    def heartbeat(self,ident,lease,done,on_progress=None):
        while not done.wait(10):
            try:
                now=time.time()
                with self.catalog.write_tx() as db:
                    row=db.execute("SELECT token FROM parts_import_jobs WHERE id=%s AND lease=%s AND status='running' AND lease_until>%s",(ident,lease,now)).fetchone()
                    if not row:
                        return
                    db.execute("UPDATE parts_import_jobs SET lease_until=%s,updated=%s WHERE id=%s AND lease=%s",(now+LEASE,now,ident,lease))
                    db.execute("UPDATE parts_manual_import_lock SET updated_at=%s WHERE id=1 AND lock_token=%s",(now,row["token"]))
                if on_progress:on_progress(time.monotonic())
            except Exception:
                log.warning("Parts import heartbeat failed")

    def _next_item(self,ident,lease):
        with self.catalog.write_tx() as db:
            row=db.execute("SELECT * FROM parts_import_jobs WHERE id=%s AND lease=%s AND status='running' AND lease_until>%s FOR UPDATE",(ident,lease,time.time())).fetchone()
            if not row:
                return None
            items,results=json.loads(row["items"]),json.loads(row["results"])
            if row["stop"] or len(results)>=len(items):
                db.execute("UPDATE parts_import_jobs SET status=%s,current='',updated=%s,lease_until=0 WHERE id=%s AND lease=%s",
                           ("stopped" if row["stop"] and len(results)<len(items) else "complete",time.time(),ident,lease))
                db.execute("DELETE FROM parts_manual_import_lock WHERE id=1 AND lock_token=%s",(row["token"],))
                return None
            index=len(results)
            item=items[index]
            db.execute("UPDATE parts_import_jobs SET current=%s WHERE id=%s AND lease=%s",(item["part_number"],ident,lease))
            return index,item

    def _finish_item(self,ident,lease,index,item,draft,failed):
        pn=item["part_number"]
        with self.catalog.write_tx() as db:
            row=db.execute("SELECT * FROM parts_import_jobs WHERE id=%s AND lease=%s AND status='running' AND lease_until>%s FOR UPDATE",(ident,lease,time.time())).fetchone()
            if not row or row["stop"]:
                return False
            results=json.loads(row["results"])
            if len(results)!=index or json.loads(row["items"])[index]!=item:
                return False
            result={"part_number":pn,"status":"duplicate"}
            if failed:
                result={"part_number":pn,"status":"failed","name":"Import failed"}
            elif draft is not None:
                data=clean_payload(draft)
                codes={normalize_part_number(pn),data["part_number_norm"]}-{""}
                duplicate=False
                for existing in db.execute("SELECT part_number_norm,oem_numbers_json FROM parts_manual_items"):
                    known={existing["part_number_norm"]}
                    known.update(normalize_part_number(x) for x in json.loads(existing["oem_numbers_json"] or "[]"))
                    if known & codes:
                        duplicate=True
                        break
                if not duplicate:
                    pid=uuid.uuid4().hex[:16]
                    self.catalog.insert_part(db,pid,data,row["actor_id"],row["actor_name"])
                    result={"part_number":pn,"status":"imported","id":pid,"name":data["name"]}
            results.append(result)
            now=time.time()
            db.execute("UPDATE parts_import_jobs SET results=%s,updated=%s,lease_until=%s WHERE id=%s AND lease=%s",
                       (json.dumps(results),now,now+LEASE,ident,lease))
            db.execute("UPDATE parts_manual_import_lock SET processed=%s,imported=%s,updated_at=%s WHERE id=1 AND lock_token=%s",
                       (len(results),sum(r["status"]=="imported" for r in results),now,row["token"]))
            return True

    def release(self,ident,lease):
        """Release only this worker's lease after it has stopped processing."""
        with self.catalog.write_tx() as db:
            return db.execute("UPDATE parts_import_jobs SET lease='',lease_until=0,updated=%s WHERE id=%s AND lease=%s AND status='running'",(time.time(),ident,lease)).rowcount==1

    def process(self,ident,lease,ai_fn,shutdown=None,on_progress=None):
        from backend.ai.parts_ai_lookup import enrich_part_with_ai
        done=threading.Event()
        thread=threading.Thread(target=self.heartbeat,args=(ident,lease,done,on_progress),daemon=True)
        thread.start()
        try:
            while shutdown is None or not shutdown.is_set():
                next_item=self._next_item(ident,lease)
                if next_item is None:
                    return
                index,item=next_item
                draft=None
                failed=False
                try:
                    if not self.catalog.find_existing_part(item["part_number"]):
                        draft=enrich_part_with_ai(**{k:item.get(k,"") for k in
                            ("part_number","name","manufacturer","equipment_type","related_context","source_urls")},ai_fn=ai_fn,visual_registry=self.visual_registry,
                            identity_lookup=self.catalog.get_verified_identity)["draft"]
                        clean_payload(draft)
                except Exception:
                    failed=True
                    log.warning("Parts enrichment failed")
                if shutdown is not None and shutdown.is_set():
                    return
                if not self._finish_item(ident,lease,index,item,draft,failed):
                    return
                if on_progress:on_progress(time.monotonic())
        finally:
            done.set()
            thread.join(timeout=2)
            # Once processing returns there can be no more catalog writes
            # from this lease. An expired/replaced lease is unaffected.
            self.release(ident,lease)

    def run(self,shutdown,ai_fn,on_progress=None):
        while not shutdown.is_set():
            try:
                job=self.claim()
                if on_progress:on_progress(time.monotonic())
                if job:
                    self.process(*job,ai_fn,shutdown=shutdown,on_progress=on_progress)
                else:
                    shutdown.wait(3)
            except Exception:
                log.warning("Parts import worker operation failed")
                shutdown.wait(5)
