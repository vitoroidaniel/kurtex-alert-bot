"""Live PostgreSQL-backed Parts Manual. No bundled content or SQLite fallback."""
import json
import os
import re
import threading
from contextlib import contextmanager

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

_lock = threading.Lock()
_pool = None
_pid = None
ID = re.compile(r"[a-zA-Z0-9_-]{1,80}\Z")
CATEGORIES = {"air","brakes","engine","electrical","aftertreatment","reefer","trailer"}
TEXT_FIELDS = ("name","cat","loc","icon","keywords","what","works","fix","source","url")
ARRAY_FIELDS = ("issues","checks")


def validate(item):
    if not isinstance(item,dict) or not isinstance(item.get("id"),str) or not ID.fullmatch(item["id"]):
        raise ValueError("Invalid part ID")
    result = {"id":item["id"]}
    for key in TEXT_FIELDS:
        value = item.get(key,"")
        if not isinstance(value,str) or len(value)>10000:
            raise ValueError("Invalid catalog field")
        result[key] = value.strip()
    if not result["name"] or result["cat"] not in CATEGORIES:
        raise ValueError("Name and recognized category required")
    if result["icon"] and not re.fullmatch(r"ph-[a-z0-9-]+",result["icon"]):
        raise ValueError("Invalid icon")
    result["icon"] = result["icon"] or "ph-wrench"
    if result["url"] and not result["url"].startswith("https://"):
        raise ValueError("Use an HTTPS reference")
    for key in ARRAY_FIELDS:
        value = item.get(key,[])
        if not isinstance(value,list) or len(value)>100 or any(not isinstance(v,str) or len(v)>2000 for v in value):
            raise ValueError("Invalid catalog list")
        result[key] = value
    result["common"] = item.get("common") is True
    return result


def pool():
    global _pool,_pid
    with _lock:
        if _pool is not None and _pid == os.getpid():
            return _pool
        dsn = os.getenv("KURTEX_PARTS_DATABASE_URL")
        if not dsn:
            raise RuntimeError("PostgreSQL catalog is not configured")
        candidate = ConnectionPool(dsn,min_size=1,max_size=4,timeout=5,max_waiting=20,
                                   kwargs={"connect_timeout":5,"application_name":"kurtex-parts"},open=False)
        try:
            candidate.open(wait=True,timeout=10)
            with candidate.connection() as conn, conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex-catalog-v1',0))")
                conn.execute("CREATE SCHEMA IF NOT EXISTS kurtex_catalog")
                conn.execute("""CREATE TABLE IF NOT EXISTS kurtex_catalog.parts (
                    id text PRIMARY KEY, payload jsonb NOT NULL,
                    updated_by text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
                    CHECK(jsonb_typeof(payload)='object' AND payload->>'id'=id))""")
        except BaseException:
            candidate.close()
            raise
        _pool,_pid = candidate,os.getpid()
        return _pool


@contextmanager
def transaction():
    with pool().connection() as conn, conn.transaction():
        conn.execute("SET LOCAL statement_timeout = '5s'")
        yield conn


def page(*, after="", limit=100):
    if not isinstance(after,str) or len(after)>80 or type(limit) is not int or not 1<=limit<=100:
        raise ValueError("Invalid catalog page")
    with transaction() as conn:
        rows = conn.execute("""SELECT id,payload FROM kurtex_catalog.parts
            WHERE id>%s ORDER BY id LIMIT %s""",(after,limit+1)).fetchall()
    more = len(rows)>limit
    rows = rows[:limit]
    return {"items":[r[1] for r in rows],"next_cursor":rows[-1][0] if more else None}


def search(query,limit=8):
    terms = list(dict.fromkeys(re.findall(r"[a-z0-9_-]{3,}",str(query).lower())))[:16]
    if not terms:
        return []
    with transaction() as conn:
        rows = conn.execute("""SELECT payload FROM kurtex_catalog.parts
            WHERE EXISTS (SELECT 1 FROM unnest(%s::text[]) AS term
              WHERE strpos(lower(payload::text),term)>0)
            ORDER BY id LIMIT 100""",(terms,)).fetchall()
    return [r[0] for r in rows]


def save(item,actor):
    item = validate(item)
    with transaction() as conn:
        conn.execute("""INSERT INTO kurtex_catalog.parts(id,payload,updated_by)
            VALUES (%s,%s,%s) ON CONFLICT(id) DO UPDATE SET
            payload=excluded.payload,updated_by=excluded.updated_by,updated_at=now()""",
            (item["id"],Jsonb(item),str(actor)))
    return item


def remove(part_id):
    if not isinstance(part_id,str) or not ID.fullmatch(part_id):
        raise ValueError("Invalid part ID")
    with transaction() as conn:
        return conn.execute("DELETE FROM kurtex_catalog.parts WHERE id=%s",(part_id,)).rowcount==1
