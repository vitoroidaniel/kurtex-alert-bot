"""Database-owned supplier trust policy; one-time defaults, fail closed on storage error."""
import re
from ipaddress import ip_address
import time
from threading import Lock
from urllib.parse import urlsplit
from backend.storage.db import cache_scope,get_data_dir,write_tx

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
_CACHE={}

SUPPLIER_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS parts_suppliers (domain TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1, priority INTEGER NOT NULL DEFAULT 50, browser_enabled INTEGER NOT NULL DEFAULT 0, adapter TEXT NOT NULL DEFAULT 'generic')",
    "CREATE TABLE IF NOT EXISTS parts_supplier_migrations (id TEXT PRIMARY KEY)",
)
AUDIT_SCHEMA = "CREATE TABLE IF NOT EXISTS parts_supplier_audit (id INTEGER PRIMARY KEY,domain TEXT NOT NULL,actor TEXT NOT NULL,previous_enabled INTEGER NOT NULL,previous_priority INTEGER NOT NULL,enabled INTEGER NOT NULL,priority INTEGER NOT NULL,created INTEGER NOT NULL)"


def init(db):
    for statement in SUPPLIER_SCHEMA:
        db.execute(statement)
    if db.execute("INSERT INTO parts_supplier_migrations VALUES ('initial-v1') ON CONFLICT DO NOTHING").rowcount:
        db.executemany("INSERT INTO parts_suppliers(domain,adapter) VALUES (?,?) ON CONFLICT DO NOTHING",[(d,"generic") for d in INITIAL_DOMAINS])
    if db.execute("INSERT INTO parts_supplier_migrations VALUES ('reviewed-air-spring-sources-v2') ON CONFLICT DO NOTHING").rowcount:
        db.executemany("INSERT INTO parts_suppliers(domain,adapter) VALUES (?,?) ON CONFLICT DO NOTHING",[(d,"generic") for d in ("truckspring.com","firestoneairide.com")])

def policies():
    global _CACHE
    with _LOCK:
        key=cache_scope(get_data_dir())
        hit=_CACHE.get(key)
        if hit and hit[0]>time.monotonic():
            return hit[1]
        with write_tx() as db:
            init(db)
            rows=tuple((r[0],r[1]) for r in db.execute("SELECT domain,priority FROM parts_suppliers WHERE enabled=1 ORDER BY priority DESC,domain"))
        if len(_CACHE)>=16:
            _CACHE.clear()
        _CACHE[key]=(time.monotonic()+30,rows)
        return rows

def domains():
    return tuple(d for d,_ in policies())


def priority_for(url):
    d=domain_for(url)
    return next((p for host,p in policies() if host==d),0) if d else 0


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


def configure(domain,enabled,priority,actor):
    """Only existing reviewed suppliers can be changed via the developer API."""
    if type(enabled) is not bool or type(priority) is not int or not 0<=priority<=100:
        raise ValueError("Expected enabled flag and priority between 0 and 100")
    domain=str(domain or "").strip().lower()
    with write_tx() as db:
        init(db)
        row=db.execute("SELECT enabled,priority FROM parts_suppliers WHERE domain=?",(domain,)).fetchone()
        if not row:
            raise ValueError("Unknown supplier")
        db.execute("UPDATE parts_suppliers SET enabled=?,priority=? WHERE domain=?",(int(enabled),priority,domain))
        db.execute(AUDIT_SCHEMA)
        db.execute("INSERT INTO parts_supplier_audit(domain,actor,previous_enabled,previous_priority,enabled,priority,created) VALUES(?,?,?,?,?,?,?)",(domain,str(actor),row[0],row[1],int(enabled),priority,int(time.time())))
    with _LOCK:
        _CACHE.pop(cache_scope(get_data_dir()),None)
    return inventory()
