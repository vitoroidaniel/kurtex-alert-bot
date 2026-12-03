"""Native core transaction and cursor ownership."""
from contextlib import contextmanager
from psycopg.rows import dict_row
from backend.storage.postgres_runtime import pool

@contextmanager
def core_transaction(*, write=False, scope=None):
    if scope is not None and (not write or not isinstance(scope, str) or not scope):
        raise ValueError("A scoped transaction requires a nonempty write scope")
    with pool().connection() as raw, raw.transaction():
        settings = (
            "SET LOCAL search_path TO kurtex_core, pg_catalog; "
            "SET LOCAL statement_timeout = '30s'; "
            "SET LOCAL lock_timeout = '10s'"
        )
        if not write:
            settings = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; " + settings
        raw.execute(settings, prepare=False)
        if write and scope is None:
            raw.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex-core-writer-v1',0))")
        elif write:
            raw.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended('kurtex-core-writer-v1',0))")
            raw.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (scope,))
        if not raw.execute("SELECT 1 FROM kurtex_core.migration_receipt WHERE version=1").fetchone():
            raise RuntimeError("Core PostgreSQL migration has not been verified")
        yield raw

class _LegacyCursor:
    """Explicit recovery/test adapter; never a PostgreSQL error fallback."""
    def __init__(self, conn):
        self.conn = conn

    def execute(self, statement, params=()):
        return self.conn.execute(statement.replace("%s", "?"), params)

@contextmanager
def repository_cursor(db, data_dir, *, write=False, scope=None):
    if db.postgres_enabled():
        with core_transaction(write=write, scope=scope) as conn:
            with conn.cursor(row_factory=dict_row) as cursor:
                yield cursor
        return
    with (db.write_tx(data_dir) if write else db.read_conn(data_dir)) as conn:
        yield _LegacyCursor(conn)


def increment_version(cursor, key):
    """Atomic version increment within the caller's native SQL transaction."""
    row = cursor.execute(
        """INSERT INTO meta(key,value) VALUES (%s,'1')
           ON CONFLICT(key) DO UPDATE SET value=CAST(CAST(meta.value AS BIGINT)+1 AS TEXT)
           RETURNING value""", (key,),
    ).fetchone()
    return int(row["value"])
