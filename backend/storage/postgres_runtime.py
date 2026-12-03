"""Staging PostgreSQL runtime connection pool, shared by migrated domains.

No implicit SQLite fallback. The explicit DSN is required for every runtime
operation. Schema creation is performed by the staging bootstrap before serving.
"""
from contextlib import contextmanager
import os
import threading

from psycopg_pool import ConnectionPool

_lock = threading.Lock()
_pool = None
_pid = None

def pool():
    global _pool,_pid
    with _lock:
        if _pool is not None and _pid == os.getpid():
            return _pool
        dsn = os.getenv("KURTEX_RUNTIME_DATABASE_URL")
        if not dsn:
            raise RuntimeError("PostgreSQL runtime DSN missing")
        # Allow a burst from 50 agents to queue while keeping database
        # connections and wait time capped.
        candidate = ConnectionPool(dsn,min_size=4,max_size=8,timeout=5,max_waiting=64,
            kwargs={"connect_timeout":5,"application_name":"kurtex-runtime"},open=False)
        try:
            candidate.open(wait=True,timeout=10)
        except BaseException:
            candidate.close()
            raise
        _pool,_pid = candidate,os.getpid()
        return _pool

@contextmanager
def transaction():
    with pool().connection() as conn, conn.transaction():
        conn.execute("SET LOCAL search_path TO kurtex_runtime, pg_catalog")
        conn.execute("SET LOCAL statement_timeout = '10s'")
        conn.execute("SET LOCAL lock_timeout = '5s'")
        yield conn
