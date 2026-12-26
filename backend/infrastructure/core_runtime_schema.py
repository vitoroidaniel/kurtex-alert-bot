"""Prepare security and operational runtime sequences after native reconciliation.

Preserve source AUTOINCREMENT watermarks; do not modify migrated records.
"""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from psycopg import sql
from backend.infrastructure.store_runtime_schema import add_row_numbers,core_reference,link_children,set_defaults

NUMBERED=("bot_feedback_messages","bot_feedback_events","dashboard_release_notes","dashboard_release_plans","feedback_private_notes")
CHILDREN=("bot_feedback_messages","bot_feedback_events","bot_feedback_followers","feedback_private_notes","feedback_note_reactions")
# Tables the shared stores write to with the defaults of the table definition.
SUPPORT=("bot_feedback",*NUMBERED,"bot_feedback_followers","feedback_note_reactions","notifications")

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
        with core_reference() as reference:
            set_defaults(conn,schema,reference,SUPPORT)
            link_children(conn,schema,reference,CHILDREN)
        add_row_numbers(conn,schema,("security_events",*NUMBERED),watermarks)
        for name,columns in (("notifications",("user_key","seen","created_at")),("active_alerts",("taken_by_id",)),
                             ("bot_feedback_messages",("feedback_id","id")),("feedback_private_notes",("feedback_id","id")),
                             ("bot_feedback_events",("feedback_id","created_at"))):
            conn.execute(sql.SQL("CREATE INDEX ON {} ({})").format(t(name),sql.SQL(",").join(map(sql.Identifier,columns))))
