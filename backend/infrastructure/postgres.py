"""Explicit PostgreSQL connection and transaction boundaries; not a SQLite adapter."""
from contextlib import contextmanager
from urllib.parse import urlsplit

def validate_url(url, private_only=False):
    parsed=urlsplit(url)
    if parsed.scheme not in ("postgres","postgresql") or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("A PostgreSQL connection URL is required")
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
        with self.pool.connection(timeout=5) as conn:
            with conn.transaction():
                if read_only:conn.execute("SET TRANSACTION READ ONLY")
                yield conn
