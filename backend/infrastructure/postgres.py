"""Explicit PostgreSQL connection and transaction boundaries; not a SQLite adapter."""
from contextlib import contextmanager
import time
from urllib.parse import urlsplit,parse_qsl
from psycopg.conninfo import conninfo_to_dict
from psycopg.errors import DeadlockDetected,LockNotAvailable
from backend.core import ops_metrics

def validate_url(url, private_only=False):
    parsed=urlsplit(url)
    if parsed.scheme not in ("postgres","postgresql") or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("A PostgreSQL connection URL is required")
    # libpq URI parameters must not override the inspected destination.
    options=conninfo_to_dict(url)
    allowed={"sslmode","sslrootcert","sslcert","sslkey","application_name"}
    keys=[k for k,_ in parse_qsl(parsed.query,keep_blank_values=True,strict_parsing=True)]
    if parsed.fragment or len(keys)!=len(set(keys)) or any(k not in allowed for k in keys) or any(k in options for k in ("hostaddr","service","options")):
        raise ValueError("Unexpected PostgreSQL connection override")
    if options.get("host")!=parsed.hostname or "," in parsed.hostname or options.get("dbname")!=parsed.path.lstrip("/"):
        raise ValueError("PostgreSQL target mismatch")
    if private_only and not parsed.hostname.endswith(".railway.internal"):
        raise ValueError("Validation requires Railway private networking")
    return url

class Postgres:
    def __init__(self,url,*,private_only=False,min_size=1,max_size=4):
        from psycopg_pool import ConnectionPool
        from psycopg.rows import dict_row
        if not 1<=min_size<=max_size<=16:raise ValueError("Invalid pool limits")
        self.pool=ConnectionPool(conninfo=validate_url(url,private_only),
            min_size=min_size,max_size=max_size,timeout=5,open=False,
            kwargs={"connect_timeout":5,"row_factory":dict_row,
                    "options":"-c statement_timeout=10000 -c lock_timeout=3000 -c idle_in_transaction_session_timeout=15000"})

    def __enter__(self):
        try:self.pool.open(wait=True,timeout=15)
        except BaseException:
            self.pool.close()
            raise
        return self

    def __exit__(self,*_):
        self.pool.close()

    @contextmanager
    def transaction(self,read_only=False):
        asked=time.monotonic()
        with self.pool.connection(timeout=5) as conn:
            started=time.monotonic()
            ops_metrics.db_sample("wait",started-asked)
            try:
                with conn.transaction():
                    if read_only:conn.execute("SET TRANSACTION READ ONLY")
                    yield conn
            except (LockNotAvailable,DeadlockDetected):
                ops_metrics.db_sample("lock",time.monotonic()-started,locked=True)
                raise
            finally:
                ops_metrics.db_sample("read" if read_only else "write",time.monotonic()-started)
