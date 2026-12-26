"""Background jobs of the shared stores, run by the worker service on PostgreSQL.

These are the same steps that the SQLite application runs in its own threads:
planned release posts, part searches people wait for, and catalog checks.
"""
import logging
import threading

from backend.ai.parts.identity import use_identity_source
from backend.storage import db, parts_catalog_maintenance, parts_enrichment_jobs, release_plans

log=logging.getLogger(__name__)


def choose_database(catalog):
    """The whole worker process uses one import, so jobs and their helper threads find it without a request."""
    db.use_database(catalog.stores)
    use_identity_source(catalog.get_verified_identity)


class Job:
    """Repeats a step until shutdown. A failed step is logged and tried again later."""

    def __init__(self,name,step,wait):
        self.name,self.step,self.wait=name,step,wait
        self.thread=None

    def run(self,shutdown):
        while not shutdown.is_set():
            busy=False
            try:
                busy=self.step()
            except Exception as exc:
                log.warning("%s failed: %s SQLSTATE=%s",self.name,type(exc).__name__,getattr(exc,"sqlstate",None))
            if not busy:
                shutdown.wait(self.wait)

    def start(self,shutdown):
        self.thread=threading.Thread(target=self.run,args=(shutdown,),name=self.name,daemon=True)
        self.thread.start()

    def alive(self):
        return self.thread is not None and self.thread.is_alive()


def jobs(*,parts,ai):
    """Planned posts always; the jobs of the parts manual only where its worker is enabled."""
    def planned():
        # Several posts of one check go out together, so there is nothing left to hurry for.
        release_plans.publish_due(None)
    result=[Job("planned-updates",planned,20)]
    if parts:
        result.append(Job("parts-enrichment",lambda:parts_enrichment_jobs.run_once(ai),1))
        if parts_catalog_maintenance.enabled():
            result.append(Job("parts-maintenance",parts_catalog_maintenance.run_once,60))
    return result
