import json
import sqlite3
import unittest
from backend.storage import case_versions as versions


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE cases(id TEXT PRIMARY KEY, unit_number TEXT, data_json TEXT);
            CREATE TABLE case_units(case_id TEXT, position INTEGER, unit_number TEXT, equipment_type TEXT);
            INSERT INTO case_units VALUES('a',0,'257','truck'),('a',1,'RT20','reefer');
        """)
        self.case = {"id":"a", "unit_number":"257 +rt20", "issue_text":"long "*200,
                     "unit_equipment":'[["257","truck"],["RT20","reefer"]]',
                     "expenses":[{"amount":"22.10","shop":"A"}]}
        self.db.execute("INSERT INTO cases VALUES('a',?,?)",(self.case["unit_number"],json.dumps(self.case)))

    def change(self):
        before = versions.snapshot(self.case)
        after = dict(self.case, issue_text="resolved", expenses=[], unit_number="257")
        return versions.record(self.db, after, before, {"id":7}, "now")

    def test_access_and_full_values(self):
        key = self.change()
        diff = versions.read(self.db, "a", key, "7", False)
        self.assertEqual(diff["issue"]["before"]["issue_text"], self.case["issue_text"])
        self.assertEqual(diff["costs"]["before"]["expenses"], self.case["expenses"])
        self.assertEqual(diff["units"]["before"]["unit_equipment"], self.case["unit_equipment"])
        self.assertIsNone(versions.read(self.db, "b", key, 7, True))
        self.assertIsNone(versions.read(self.db, "a", key, 8, False))
        self.assertEqual(versions.read(self.db, "a", key, 8, True), diff)
        self.db.execute("DELETE FROM cases")
        self.assertIsNone(versions.read(self.db, "a", key, 7, True))

    def test_rollback(self):
        self.db.execute("BEGIN")
        key = self.change()
        self.db.rollback()
        self.assertIsNone(versions.read(self.db, "a", key, 7, True))

    def test_consistency(self):
        self.assertEqual(versions.check(self.db), (1,0))
        self.db.execute("DELETE FROM case_units WHERE position=1")
        self.assertEqual(versions.check(self.db), (1,1))
        self.assertEqual(self.db.execute("SELECT count(*) FROM case_units").fetchone()[0], 1)
