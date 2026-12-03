import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from psycopg import connect, sql
from scripts.postgres_rehearsal import migrate

@unittest.skipUnless(os.getenv("KURTEX_TEST_POSTGRES_URL"),"isolated PostgreSQL test database not configured")
class RehearsalIntegrationTests(unittest.TestCase):
    def test_copy_verify_and_refuse_existing_schema(self):
        dsn = os.environ["KURTEX_TEST_POSTGRES_URL"]
        schema = "kurtex_rehearsal_test_"+uuid.uuid4().hex[:12]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"backup.sqlite3"
            with sqlite3.connect(path) as c:
                c.execute("CREATE TABLE cases(id TEXT PRIMARY KEY,data_json TEXT NOT NULL)")
                c.execute("INSERT INTO cases VALUES(?,?)",("a",'{"id":"a","amount":"10.20","workspace_notes":[{"text":"hello"}]}'))
            try:
                result = migrate(path,dsn,schema)
                self.assertEqual(result["raw_tables"]["cases"]["rows"],1)
                self.assertEqual(result["projection"]["counts"]["v2_case_notes"],1)
                self.assertEqual(result["projection"]["parsed_amount_cents_all_records"],1020)
                with self.assertRaises(Exception):
                    migrate(path,dsn,schema)
                with connect(dsn) as c:
                    self.assertEqual(c.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(schema,"cases"))).fetchone()[0],1)
            finally:
                # Only this unique test-created schema, on the dedicated test database.
                with connect(dsn) as c:
                    c.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
