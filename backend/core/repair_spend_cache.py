"""Bounded process-local analytics cache keyed by durable case version.

The original report builder remains the reference implementation. Streams
rows from a consistent SQLite read transaction instead of retaining all case
objects in memory. Authorization must be checked by the caller.
"""
from collections import OrderedDict
import json
import threading
import time
from backend.core.app_time import chicago_now
from backend.core.case_snapshot import normalize
from backend.core.repair_spend import build_repair_spend
from backend.storage import db

MAX_ENTRIES=24
TTL_SECONDS=30
_lock=threading.Lock()
_cache=OrderedDict()

def cached_report(data_dir,start,end,period,equipment,dataset):
    today=chicago_now().date().isoformat()
    with db.read_conn(data_dir) as conn:
        conn.execute("BEGIN")
        try:
            row=conn.execute("SELECT value FROM meta WHERE key='cases_version'").fetchone()
            version=int(row[0]) if row else 0
            key=(str(data_dir),version,today,start,end,period,equipment,dataset)
            with _lock:
                hit=_cache.get(key)
                if hit and time.monotonic()-hit[0]<TTL_SECONDS:
                    _cache.move_to_end(key)
                    conn.execute("COMMIT")
                    return hit[1]
            records=(normalize(json.loads(row[0])) for row in conn.execute(
                "SELECT data_json FROM cases ORDER BY opened_at DESC, id DESC"))
            result=build_repair_spend(records,start,end,period,equipment,dataset)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    with _lock:
        _cache[key]=(time.monotonic(),result)
        _cache.move_to_end(key)
        while len(_cache)>MAX_ENTRIES:
            _cache.popitem(last=False)
    return result
