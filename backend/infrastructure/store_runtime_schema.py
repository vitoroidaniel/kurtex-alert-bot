"""Gives imported tables the behaviour the shared stores rely on.

The import copies exact values into plain typed columns. A running application
also needs what SQLite kept in the table definition: column defaults, new row
numbers and the removal of child rows. All of it is read from the definitions in
the application code, never from customer data. No imported row is changed.
"""
from contextlib import closing, contextmanager
import re
import sqlite3
import tempfile

from psycopg import sql

TYPES = {"TEXT": "text", "INTEGER": "bigint", "REAL": "double precision"}
UTC_TEXT = "to_char(statement_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')"
LITERAL = re.compile(r"(?:'(?:[^']|'')*'|-?\d+(?:\.\d+)?)")


@contextmanager
def core_reference():
    """An empty SQLite database, exactly as the application creates it."""
    from backend.storage import db
    with tempfile.TemporaryDirectory() as folder:
        conn, _ = db._ensure_ready(folder, force_migrations=True)
        with closing(conn):
            yield conn


@contextmanager
def parts_reference():
    from backend.ai.parts_providers import USAGE_SCHEMA
    from backend.ai.parts_visual_search import VERDICT_SCHEMA
    from backend.storage import parts_catalog_maintenance, parts_enrichment_jobs, parts_intelligence_store, parts_manual_store
    from backend.storage.parts_supplier_registry import AUDIT_SCHEMA, SUPPLIER_SCHEMA
    with closing(sqlite3.connect(":memory:")) as conn:
        for statement in (*parts_intelligence_store.SCHEMA, *parts_enrichment_jobs.SCHEMA, *parts_catalog_maintenance.SCHEMA,
                          *SUPPLIER_SCHEMA, AUDIT_SCHEMA, USAGE_SCHEMA, VERDICT_SCHEMA, *parts_manual_store.IDENTITY_SCHEMA):
            conn.execute(statement)
        yield conn


def columns(reference, table):
    return [dict(zip(("cid", "name", "type", "notnull", "default", "pk"), row))
            for row in reference.execute('PRAGMA table_info("' + table + '")')]


def tables(reference):
    return [row[0] for row in reference.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def create_missing(conn, schema, reference):
    """Tables that SQLite creates on first use, so a snapshot may not have them yet."""
    created = []
    for table in tables(reference):
        target = sql.Identifier(schema, table)
        if conn.execute("SELECT to_regclass(%s) AS found", (target.as_string(conn),)).fetchone()["found"]:
            continue
        cols = columns(reference, table)
        keys = [c["name"] for c in sorted((c for c in cols if c["pk"]), key=lambda c: c["pk"])]
        declarations = [sql.SQL("{} {}{}").format(sql.Identifier(c["name"]), sql.SQL(TYPES[c["type"].upper()]),
                                                  sql.SQL(" NOT NULL" if c["notnull"] else "")) for c in cols]
        declarations.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(map(sql.Identifier, keys))))
        conn.execute(sql.SQL("CREATE TABLE {} ({})").format(target, sql.SQL(",").join(declarations)))
        created.append(table)
    return created


def set_defaults(conn, schema, reference, names):
    for table in names:
        for column in columns(reference, table):
            value = column["default"]
            if value is None:
                continue
            if value.upper() == "CURRENT_TIMESTAMP":
                value = UTC_TEXT
            elif not LITERAL.fullmatch(value):
                raise ValueError("Unsupported column default: " + table + "." + column["name"])
            conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} SET DEFAULT {}").format(
                sql.Identifier(schema, table), sql.Identifier(column["name"]), sql.SQL(value)))


def add_row_numbers(conn, schema, names, watermarks=None):
    """Continue after the highest number ever given out, also when that row is gone."""
    for table in names:
        target = sql.Identifier(schema, table)
        sequence = sql.Identifier(schema, table + "_runtime_seq")
        highest = conn.execute(sql.SQL("SELECT coalesce(max(id),0) AS n FROM {}").format(target)).fetchone()["n"]
        start = max(int(highest), int((watermarks or {}).get(table, 0))) + 1
        conn.execute(sql.SQL("CREATE SEQUENCE {} AS bigint START WITH {}").format(sequence, sql.Literal(start)))
        conn.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id SET DEFAULT nextval({}::regclass)").format(
            target, sql.Literal(sequence.as_string(conn))))
        conn.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY {}.id").format(sequence, target))


def link_children(conn, schema, reference, names):
    """NOT VALID: rows from before the import are kept as they are, new rows and deletions are checked."""
    for table in names:
        for row in reference.execute('PRAGMA foreign_key_list("' + table + '")').fetchall():
            _, _, parent, column, parent_column, _, on_delete, _ = tuple(row)
            if on_delete != "CASCADE":
                raise ValueError("Unsupported link: " + table)
            conn.execute(sql.SQL("ALTER TABLE {} ADD FOREIGN KEY ({}) REFERENCES {} ({}) ON DELETE CASCADE NOT VALID").format(
                sql.Identifier(schema, table), sql.Identifier(column), sql.Identifier(schema, parent), sql.Identifier(parent_column)))


def prepare_parts(conn, schema):
    with parts_reference() as reference:
        create_missing(conn, schema, reference)
        set_defaults(conn, schema, reference, tables(reference))
    add_row_numbers(conn, schema, ("parts_engine_events", "parts_correction_log", "parts_supplier_audit", "parts_identity_archive"))
    conn.execute(sql.SQL("CREATE INDEX ON {} (created)").format(sql.Identifier(schema, "parts_engine_events")))
    conn.execute(sql.SQL("CREATE INDEX ON {} (status,created)").format(sql.Identifier(schema, "parts_enrichment_jobs")))
    conn.execute(sql.SQL("CREATE INDEX ON {} (actor,status)").format(sql.Identifier(schema, "parts_enrichment_jobs")))
