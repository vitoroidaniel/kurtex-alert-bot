"""Lets the shared stores in backend/storage run on the migrated PostgreSQL schemas.

The stores keep one SQL text for both databases: portable statements with `?`
placeholders. This module only changes the placeholder style and CURRENT_TIMESTAMP,
returns rows that can be read by name and by position, and serializes writers the
way SQLite does.
It is not a SQL translator: a statement that PostgreSQL does not understand fails.
Tables are created by the verified import, never here.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from functools import lru_cache
import re

from psycopg import sql

IMPORT_ID = re.compile(r"[a-f0-9]{32}")
SETUP = re.compile(r"\s*CREATE\s+(TABLE|INDEX|UNIQUE\s+INDEX)\s+IF\s+NOT\s+EXISTS\b", re.I)
QUOTED = re.compile(r"('(?:[^']|'')*')")


NOW = "to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')"  # what CURRENT_TIMESTAMP is in SQLite: UTC, as text


@lru_cache(maxsize=1024)
def placeholders(text):
    parts = QUOTED.split(text.replace("%", "%%"))
    return "".join(part if index % 2 else part.replace("?", "%s").replace("CURRENT_TIMESTAMP", NOW) for index, part in enumerate(parts))


class Row:
    """Reads like sqlite3.Row: by name, by position, and in column order."""
    __slots__ = ("_names", "_values")

    def __init__(self, names, values):
        self._names = names
        self._values = tuple(_plain(value) for value in values)

    def keys(self):
        return list(self._names)

    def __getitem__(self, key):
        return self._values[self._names[key] if isinstance(key, str) else key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


def _plain(value):
    """Sums and averages come back as numbers that JSON knows."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return int(value) if isinstance(value, bool) else value


def _rows(cursor):
    names = {column.name: index for index, column in enumerate(cursor.description or ())}
    return lambda values: Row(names, values)


class Result:
    def __init__(self, cursor):
        self._cursor = cursor

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        """The number the last inserted row got from its sequence, in this transaction."""
        return self._cursor.connection.execute("SELECT lastval() AS id").fetchone()["id"]

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)


class Nothing:
    rowcount = 0

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def __iter__(self):
        return iter(())


def search_path(*schemas):
    return sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.SQL(",").join(map(sql.Identifier, schemas)))


class StoreConnection:
    def __init__(self, conn):
        self._conn = conn

    @classmethod
    def within(cls, conn, *schemas):
        """For a transaction that is already open. The names in it must otherwise be qualified."""
        conn.execute(search_path(*schemas))
        return cls(conn)

    def execute(self, text, values=()):
        if SETUP.match(text):
            return Nothing()
        return Result(self._conn.cursor(row_factory=_rows).execute(placeholders(text), tuple(values)))

    def executemany(self, text, rows):
        rows = [tuple(row) for row in rows]
        if rows:
            self._conn.cursor().executemany(placeholders(text), rows)

    def has_table(self, name):
        return self._conn.execute("SELECT to_regclass(%s) AS found", (name,)).fetchone()["found"] is not None


class PostgresStoreDatabase:
    """The database behind backend.storage.db for one verified import."""

    def __init__(self, pg, import_id):
        if not isinstance(import_id, str) or not IMPORT_ID.fullmatch(import_id):
            raise ValueError("Verified native import ID required")
        self.pg = pg
        self.name = "postgresql:" + import_id
        self._path = search_path(*("kurtex_" + domain + "_" + import_id for domain in ("core", "domain", "aux", "sheets")))
        self._open = ContextVar("store_connection", default=None)

    @contextmanager
    def _transaction(self, write):
        current = self._open.get()
        if current is not None:
            if write and not current[1]:
                raise RuntimeError("Start the write transaction before reading")
            # A helper that reads while its caller holds a connection must not wait for a second one.
            yield current[0]
            return
        with self.pg.transaction(read_only=not write) as conn:
            conn.execute(self._path)
            if write:
                self.lock_writers(conn)
            store = StoreConnection(conn)
            token = self._open.set((store, write))
            try:
                yield store
            finally:
                self._open.reset(token)

    def lock_writers(self, conn):
        """One writer at a time, until the end of the transaction."""
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self.name + ":stores",))

    def read_conn(self):
        return self._transaction(False)

    def write_tx(self):
        return self._transaction(True)
