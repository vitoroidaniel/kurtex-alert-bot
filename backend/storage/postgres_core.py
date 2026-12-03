"""PostgreSQL core query interface, preserving the existing repository contract.

Only the small, explicit SQL subset used by existing repositories is adapted.
No SQLite connections are opened by this module. The writer lock preserves
legacy read/modify/write and commit-ordered event semantics during migration.
"""
from contextlib import contextmanager
import os
import re
import uuid
from psycopg import sql
from backend.storage.postgres_runtime import pool

_SCHEMA = "kurtex_core"
_AUTO_IDS = {"case_events","bot_feedback_messages","feedback_private_notes","dashboard_release_notes"}
_QUOTED = re.compile(r"('(?:''|[^'])*'|\"(?:\"\"|[^\"])*\")")
_IGNORE = re.compile(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\s+",re.I)
_INSERT = re.compile(r"^\s*INSERT\s+INTO\s+([a-z_]+)\s*\(",re.I)


def enabled():
    return os.getenv("KURTEX_CORE_STORAGE") == "postgres"


def translate(statement):
    """Translate placeholders outside SQL string literals and a few known forms."""
    statement=statement.strip().rstrip(";")
    ignored=bool(_IGNORE.match(statement))
    if ignored:
        statement=_IGNORE.sub("INSERT INTO ",statement,count=1)+" ON CONFLICT DO NOTHING"
    # Only known column-level case-insensitive ordering; never rewrite literals.
    parts=_QUOTED.split(statement)
    for i,part in enumerate(parts):
        part=part.replace("%","%%")
        if i%2==0:
            part=re.sub(r"\b([a-z_][a-z_0-9.]*)\s+COLLATE\s+NOCASE\b",r"lower(\1)",part,flags=re.I)
            part=part.replace("?","%s")
            if re.search(r"\b(?:PRAGMA|AUTOINCREMENT|sqlite_master)\b|INSERT\s+OR\s+REPLACE",part,re.I):
                raise ValueError("Unsupported SQLite-specific SQL in core runtime")
        parts[i]=part
    statement="".join(parts)
    match=_INSERT.match(statement)
    returning=bool(match and match.group(1).lower() in _AUTO_IDS and
                   not re.search(r"\bRETURNING\b",statement,re.I))
    if returning:
        statement+=" RETURNING id"
    return statement,returning


class Row:
    """Supports both positional and named access expected by existing stores."""
    def __init__(self,names,values):
        self._names=names
        self._values=tuple(values)
    def keys(self):
        return list(self._names)
    def __getitem__(self,key):
        if isinstance(key,(int,slice)):
            return self._values[key]
        return self._values[self._names.index(key)]
    def __iter__(self):
        return iter(self._values)
    def __len__(self):
        return len(self._values)


def row_factory(cursor):
    names=tuple(col.name for col in cursor.description) if cursor.description else ()
    return lambda values: Row(names,values)


class Result:
    def __init__(self,cursor,generated=False):
        self.cursor=cursor
        self.lastrowid=None
        if generated:
            row=cursor.fetchone()
            self.lastrowid=row[0] if row else None
    @property
    def rowcount(self):
        return self.cursor.rowcount
    def fetchone(self):
        return self.cursor.fetchone()
    def fetchall(self):
        return self.cursor.fetchall()
    def __iter__(self):
        return iter(self.cursor)


class Connection:
    postgres=True
    def __init__(self,conn):
        self.raw=conn
    def execute(self,statement,params=()):
        query,generated=translate(statement)
        cursor=self.raw.cursor(row_factory=row_factory)
        cursor.execute(query,tuple(params))
        return Result(cursor,generated)
    def executemany(self,statement,params):
        query,generated=translate(statement)
        if generated:
            raise ValueError("Use explicit batch inserts for generated IDs")
        cursor=self.raw.cursor(row_factory=row_factory)
        cursor.executemany(query,params)
        return Result(cursor)
    @contextmanager
    def stream(self,statement,params=()):
        query,generated=translate(statement)
        if generated:
            raise ValueError("Streaming reads only")
        with self.raw.cursor(name="core_"+uuid.uuid4().hex,row_factory=row_factory) as cursor:
            cursor.itersize=200
            cursor.execute(query,tuple(params))
            yield cursor


@contextmanager
def connect(*,write=False):
    with pool().connection() as raw,raw.transaction():
        if not write:
            raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        raw.execute("SET LOCAL search_path TO kurtex_core, pg_catalog")
        raw.execute("SET LOCAL statement_timeout = '30s'")
        raw.execute("SET LOCAL lock_timeout = '10s'")
        if write:
            raw.execute("SELECT pg_advisory_xact_lock(hashtextextended('kurtex-core-writer-v1',0))")
        if not raw.execute("SELECT 1 FROM kurtex_core.migration_receipt WHERE version=1").fetchone():
            raise RuntimeError("Core PostgreSQL migration has not been verified")
        yield Connection(raw)
