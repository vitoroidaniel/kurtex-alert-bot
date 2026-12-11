"""Prepare runtime constraints and defaults in a verified isolated Fleet Sheets schema.

No existing record is changed. Apply once after exact source reconciliation,
before routing requests to this repository. The caller owns cutover approval.
"""
import re
from psycopg import sql

def prepare(pg,schema):
    if not re.fullmatch(r"kurtex_sheets_[a-f0-9]{32}",schema):
        raise ValueError("Only isolated schemas are supported")
    def t(name):return sql.Identifier(schema,name)
    with pg.transaction() as conn:
        for table,col,default in (
            ("fleet_sheets","revision","1"),("fleet_sheets","archived","0"),
            ("fleet_sheet_rows","revision","1"),
        ):
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} SET DEFAULT {}")
                         .format(t(table),sql.Identifier(col),sql.SQL(default)))
        for table,col in (
            ("fleet_sheet_audit","created_at"),("fleet_sheet_comments","created_at"),
            ("fleet_sheet_files","created_at"),("fleet_sheet_sheet_files","created_at"),
            ("fleet_sheet_notes","created_at"),("fleet_sheet_deleted_rows","deleted_at"),
        ):
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} SET DEFAULT to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')")
                         .format(t(table),sql.Identifier(col)))
        for table in ("fleet_sheet_comments","fleet_sheet_notes","fleet_sheet_files","fleet_sheet_audit","fleet_sheet_sheet_files"):
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN actor_name SET DEFAULT ''").format(t(table)))
        for table in ("fleet_sheet_files","fleet_sheet_sheet_files"):
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN kind SET DEFAULT 'attachment'").format(t(table)))
        # Audit IDs are immutable cursor values. Continue after the largest
        # existing ID, rather than starting a second sequence from one.
        start=conn.execute(sql.SQL("SELECT coalesce(max(id),0)+1 AS n FROM {}").format(t("fleet_sheet_audit"))).fetchone()["n"]
        seq=t("fleet_sheet_audit_seq")
        conn.execute(sql.SQL("CREATE SEQUENCE {} AS bigint START WITH {}").format(seq,sql.Literal(start)))
        conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id SET DEFAULT nextval({}::regclass)")
                     .format(t("fleet_sheet_audit"),sql.Literal(seq.as_string(conn))))
        conn.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.id").format(seq,t("fleet_sheet_audit")))
        for table,col,parent,pcol,cascade in (
            ("fleet_sheet_rows","sheet_id","fleet_sheets","id",False),
            ("fleet_sheet_settings","sheet_id","fleet_sheets","id",False),
            ("fleet_sheet_comments","row_id","fleet_sheet_rows","id",True),
            ("fleet_sheet_files","row_id","fleet_sheet_rows","id",True),
            ("fleet_sheet_sheet_files","sheet_id","fleet_sheets","id",False),
            ("fleet_sheet_summary_fields","sheet_id","fleet_sheets","id",False),
            ("fleet_sheet_notes","sheet_id","fleet_sheets","id",False),
            ("fleet_sheet_cell_styles","row_id","fleet_sheet_rows","id",True),
        ):
            conn.execute(sql.SQL("ALTER TABLE {} ADD FOREIGN KEY ({}) REFERENCES {} ({}) {}")
                         .format(t(table),sql.Identifier(col),t(parent),sql.Identifier(pcol),
                                 sql.SQL("ON DELETE CASCADE" if cascade else "")))
        for table,cols in (
            ("fleet_sheet_rows",("sheet_id","position","id")),
            ("fleet_sheet_audit",("sheet_id","id")),
            ("fleet_sheet_comments",("sheet_id","row_id","created_at")),
            ("fleet_sheet_files",("sheet_id","row_id")),
            ("fleet_sheet_sheet_files",("sheet_id","created_at")),
            ("fleet_sheet_notes",("sheet_id","created_at")),
        ):
            conn.execute(sql.SQL("CREATE INDEX ON {} ({})").format(t(table),sql.SQL(",").join(map(sql.Identifier,cols))))
