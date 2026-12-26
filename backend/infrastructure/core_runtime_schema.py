"""Prepare security and operational runtime sequences after native reconciliation.

Preserve source AUTOINCREMENT watermarks; do not modify migrated records.
"""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from psycopg import sql

def prepare(pg,schema,snapshot_directory):
    if not re.fullmatch(r"kurtex_core_[a-f0-9]{32}",schema):
        raise ValueError("Verified isolated core schema required")
    path=Path(snapshot_directory)/"kurtex.sqlite3"
    if not path.is_file() or path.is_symlink() or any(path.with_name(path.name+s).exists() for s in ("-wal","-shm","-journal")):
        raise ValueError("Standalone verified SQLite snapshot required")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
        watermarks=dict(source.execute("SELECT name,seq FROM sqlite_sequence")) if source.execute(
            "SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else {}
    def t(name):
        return sql.Identifier(schema,name)
    with pg.transaction() as conn:
        for name in ("security_events","bot_feedback_messages","dashboard_release_notes","feedback_private_notes"):
            maximum=conn.execute(sql.SQL("SELECT coalesce(max(id),0) AS n FROM {}").format(t(name))).fetchone()["n"]
            start=max(int(maximum),int(watermarks.get(name,0)))+1
            sequence=t(name+"_runtime_seq")
            conn.execute(sql.SQL("CREATE SEQUENCE {} AS bigint START WITH {}").format(sequence,sql.Literal(start)))
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id SET DEFAULT nextval({}::regclass)")
                         .format(t(name),sql.Literal(sequence.as_string(conn))))
            conn.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.id").format(sequence,t(name)))
        for name,columns in (("notifications",("user_key","seen","created_at")),("active_alerts",("taken_by_id",)),
                             ("bot_feedback_messages",("feedback_id","id")),("feedback_private_notes",("feedback_id","id"))):
            conn.execute(sql.SQL("CREATE INDEX ON {} ({})").format(t(name),sql.SQL(",").join(map(sql.Identifier,columns))))
