"""Database-owned supplier trust policy; one-time defaults, fail closed on storage error."""
import re
import time
from threading import Lock
from urllib.parse import urlsplit
from backend.storage.db import read_conn,write_tx

INITIAL_DOMAINS = (
    "haldex.com", "bendix.com", "firestoneip.com", "meritor.com",
    "automann.com", "stemco.com", "skf.com", "donaldson.com",
    "fleetguard.com", "thermoking.com", "finditparts.com",
    "fleetpride.com", "truckpro.com", "class8truckparts.com",
    "jittruckparts.com", "peterbiltparts.com", "bigrigworld.com", "trpparts.com",
    "heavydutypros.com", "midwestwheel.com", "raneystruckparts.com",
    "4statetrucks.com", "cummins.com", "paccar.com", "freightliner.com",
    "hendrickson-intl.com", "safholland.com", "wabco-customercentre.com",
    "zf.com", "continental.com", "baldwinfilters.com", "dormanproducts.com",
    "truck-lite.com", "phillipsind.com", "grote.com", "velvac.com",
    "dieselpartsdirect.com", "fortpro.com", "peterbilt.com", "kenworth.com",
)

INITIAL_DOMAINS += ("anythingtruck.com","customtruck.com","vanhorntruckparts.com","allprodiesel.net")
_LOCK=Lock()
_CACHE=(0,())

def init(db):
    db.execute("CREATE TABLE IF NOT EXISTS parts_suppliers (domain TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1, priority INTEGER NOT NULL DEFAULT 50, browser_enabled INTEGER NOT NULL DEFAULT 0, adapter TEXT NOT NULL DEFAULT 'generic')")
    db.execute("CREATE TABLE IF NOT EXISTS parts_supplier_migrations (id TEXT PRIMARY KEY)")
    if db.execute("INSERT OR IGNORE INTO parts_supplier_migrations VALUES ('initial-v1')").rowcount:
        db.executemany("INSERT OR IGNORE INTO parts_suppliers(domain,adapter) VALUES (?,?)",[(d,"generic") for d in INITIAL_DOMAINS])

def domains():
    global _CACHE
    with _LOCK:
        if _CACHE[0]>time.monotonic():
            return _CACHE[1]
        with write_tx() as db:
            init(db)
            rows=tuple(r[0] for r in db.execute("SELECT domain FROM parts_suppliers WHERE enabled=1 ORDER BY priority DESC,domain"))
        _CACHE=(time.monotonic()+30,rows)
        return rows

def domain_for(url):
    try:
        host=(urlsplit(url).hostname or "").lower().rstrip(".")
        return next((d for d in sorted(domains(),key=len,reverse=True) if host==d or host.endswith("."+d)),None)
    except Exception:
        return None

def inventory():
    with write_tx() as db:
        init(db)
        return [dict(r) for r in db.execute("SELECT * FROM parts_suppliers ORDER BY priority DESC,domain")]
