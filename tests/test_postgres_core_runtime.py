import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.storage.postgres_core import Row,translate,Connection
from backend.storage.postgres_core_schema import SCHEMA
from scripts.postgres_core_cutover import copy_core,TABLES


class CoreSQLTests(unittest.TestCase):
    def test_placeholders_and_quoted_literals(self):
        self.assertEqual(translate("SELECT '?' AS q, id FROM cases WHERE id=? AND name LIKE 'A%'"),
                         ("SELECT '?' AS q, id FROM cases WHERE id=%s AND name LIKE 'A%%'",False))
    def test_known_legacy_forms(self):
        self.assertEqual(translate("INSERT OR IGNORE INTO user_shifts VALUES(?,?)"),
                         ("INSERT INTO user_shifts VALUES(%s,%s) ON CONFLICT DO NOTHING",False))
        self.assertEqual(translate("INSERT INTO case_events(case_id) VALUES(?)"),
                         ("INSERT INTO case_events(case_id) VALUES(%s) RETURNING id",True))
        self.assertEqual(translate("SELECT name FROM users ORDER BY name COLLATE NOCASE"),
                         ("SELECT name FROM users ORDER BY lower(name)",False))
        with self.assertRaises(ValueError):
            translate("PRAGMA table_info(cases)")
    def test_named_and_positional_rows(self):
        row=Row(("id","status"),("abc","open"))
        self.assertEqual(dict(row),{"id":"abc","status":"open"})
        self.assertEqual(tuple(row),("abc","open"))
        self.assertEqual(row["id"],row[0])


@unittest.skipUnless(os.getenv("KURTEX_TEST_POSTGRES_URL"),"Dedicated PostgreSQL test database required")
class CoreMigrationTests(unittest.TestCase):
    def test_real_schema_import_and_mutation(self):
        from psycopg import connect
        from backend.storage import db
        from backend.storage.case_store import _upsert_case_row
        with tempfile.TemporaryDirectory() as tmp:
            source,_=db._ensure_ready(Path(tmp))
            self.addCleanup(source.close)
            source.execute("BEGIN IMMEDIATE")
            case={"id":"fixture","status":"reported","opened_at":"2026-01-01",
                  "board_stage":"monitoring","workspace_notes":[{"id":"n","text":"alternator test"}]}
            _upsert_case_row(source,case,event_type="created")
            source.execute("COMMIT")
            with connect(os.environ["KURTEX_TEST_POSTGRES_URL"]) as target:
                try:
                    if target.execute("SELECT to_regnamespace('kurtex_core')").fetchone()[0]:
                        self.fail("Dedicated test database must not have a core schema")
                    target.execute("CREATE SCHEMA kurtex_core")
                    target.execute("SET LOCAL search_path TO kurtex_core,pg_catalog")
                    for statement in SCHEMA.split(";"):
                        if statement.strip():
                            target.execute(statement)
                    counts=dict(copy_core(source,target))
                    self.assertEqual(set(counts),set(TABLES))
                    self.assertEqual(counts["cases"],1)
                    self.assertEqual(counts["case_notes"],1)
                    pg=Connection(target)
                    case["board_stage"]="to_yard"
                    _upsert_case_row(pg,case,event_type="updated")
                    self.assertEqual(pg.execute("SELECT board_stage FROM cases WHERE id=?",("fixture",)).fetchone()[0],"to_yard")
                    self.assertEqual(pg.execute("SELECT count(*) FROM case_events WHERE case_id=?",("fixture",)).fetchone()[0],2)
                    self.assertEqual(pg.execute("SELECT count(*) FROM cases WHERE core_search_document(data_json) @@ plainto_tsquery('pg_catalog.simple',?)",("alternator",)).fetchone()[0],1)
                finally:
                    target.rollback()
