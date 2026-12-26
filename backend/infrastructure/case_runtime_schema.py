"""Prepare isolated case runtime indexes and preserve historical sequence watermarks."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from psycopg import sql


def prepare(pg,schema,snapshot_directory):
    if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema):
        raise ValueError("Only isolated schemas are supported")
    root=Path(snapshot_directory)
    path=root/"kurtex.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("Verified standalone source snapshot required")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)) as source:
        if source.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
            watermarks=dict(source.execute("SELECT name,seq FROM sqlite_sequence"))
        else:
            watermarks={}
    def t(name):return sql.Identifier(schema,name)
    with pg.transaction() as conn:
        for table,seq in (
            ("case_events","case_event_write_id_seq"),
            ("financial_audit","financial_audit_write_id_seq"),
            ("case_recycle_bin","case_recycle_write_id_seq"),
        ):
            maximum=conn.execute(sql.SQL("SELECT coalesce(max(id),0) AS n FROM {}").format(t(table))).fetchone()["n"]
            start=max(int(maximum),int(watermarks.get(table,0)))+1
            sequence=t(seq)
            conn.execute(sql.SQL("CREATE SEQUENCE {} AS bigint START WITH {}").format(sequence,sql.Literal(start)))
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id SET DEFAULT nextval({}::regclass)")
                         .format(t(table),sql.Literal(sequence.as_string(conn))))
            conn.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.id").format(sequence,t(table)))
        # New deletion archives retain exact normalized child rows as well as
        # the canonical legacy-compatible recycle record. Historical archives
        # lacking this evidence cannot be restored by the native path.
        conn.execute(sql.SQL("CREATE TABLE {} (archive_id bigint PRIMARY KEY, payload text NOT NULL, sha256 text NOT NULL)").format(t("case_recycle_children")))
        conn.execute(sql.SQL("CREATE INDEX ON {} (case_id,id DESC)").format(t("case_recycle_bin")))
        conn.execute(sql.SQL('CREATE INDEX ON {} (lower(id COLLATE "C") text_pattern_ops)').format(t("cases")))
        for table,columns in (
            ("cases",("agent_id","status","opened_at")),
            ("cases",("status","opened_at")),
            ("cases",("opened_at",)),
            ("cases",("status","reported_at")),
            ("cases",("workspace_request_id","created_by_id")),
            ("cases",("status","closed_at","board_stage","agent_id","board_rank","reported_at")),
            ("cases",("unit_number","driver_name","priority")),
            ("case_notes",("case_id","pinned","created_at")),
            ("case_attachments",("case_id","created_at")),
            ("case_events",("case_id","id")),
            ("financial_audit",("case_id","id")),
        ):
            conn.execute(sql.SQL("CREATE INDEX ON {} ({})").format(t(table),sql.SQL(",").join(map(sql.Identifier,columns))))
