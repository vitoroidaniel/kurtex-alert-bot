import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.storage import unit_tags as tags


class UnitTagsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "kurtex.sqlite3"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE cases(id TEXT PRIMARY KEY, unit_number TEXT, data_json TEXT);
        """)
        self.db.execute("INSERT INTO cases VALUES(?,?,?)", ("a", "257 +rt20", json.dumps(
            {"unit_number":"257 +rt20", "amount":"1200", "attachments":["original"]})))

    def test_parse(self):
        for s in ("257 +rt20", "257/RT20", "#257, rt20 + 257"):
            self.assertEqual(tags.unit_tags(s), ["257", "RT20"])
        for s in ("257 RT20", "257 +", "257-260", "257 + no unit"):
            self.assertEqual(tags.unit_tags(s), [s])
        self.assertEqual(tags.unit_tags("0257 + rt-20"), ["0257", "RT-20"])
        self.assertTrue(tags.has_unit("257 +rt20", "#RT20"))
        self.assertFalse(tags.has_unit("257 +rt20", "25"))

    def test_snapshot_backfill_edit_and_rollback(self):
        db = self.db
        before = db.execute("SELECT * FROM cases").fetchall()
        tags.install(db, self.path)
        tags.install(db, self.path)
        self.assertEqual(before, db.execute("SELECT * FROM cases").fetchall())
        snapshot, = self.path.parent.glob(".before-unit-tags-*")
        restored = sqlite3.connect(":memory:")
        self.addCleanup(restored.close)
        source = sqlite3.connect(snapshot)
        self.addCleanup(source.close)
        source.backup(restored)
        self.assertEqual(before, restored.execute("SELECT * FROM cases").fetchall())
        def units():
            return [row[0] for row in db.execute("SELECT unit_number FROM case_units ORDER BY position")]
        self.assertEqual(units(), ["257", "RT20"])
        db.execute("BEGIN")
        db.execute("UPDATE cases SET unit_number='099',data_json='{}'")
        tags.flush(db)
        self.assertEqual(units(), ["099"])
        db.rollback()
        self.assertEqual(units(), ["257", "RT20"])
        db.execute("INSERT INTO cases VALUES('b','257 + RT20','{}')")
        db.execute("DELETE FROM cases WHERE id='a'")
        tags.flush(db)
        self.assertEqual(units(), ["257", "RT20"])

    def test_backup_failure(self):
        with patch.object(tags, "_snapshot", side_effect=OSError):
            with self.assertRaises(OSError):
                tags.install(self.db, self.path)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.db.execute("SELECT unit_number FROM cases").fetchone()[0], "257 +rt20")
        self.assertFalse(self.db.execute("SELECT 1 FROM meta").fetchone())

    def test_equipment_upgrade_and_transaction(self):
        db = self.db
        tags._install_tags(db, self.path)
        before = db.execute("SELECT * FROM case_units").fetchall()
        with patch.object(tags, "_snapshot", side_effect=OSError):
            with self.assertRaises(OSError):
                tags.install(db, self.path)
        self.assertEqual(before, db.execute("SELECT * FROM case_units").fetchall())
        tags.install(db, self.path)
        tags.install(db, self.path)
        self.assertEqual(before, db.execute("SELECT case_id,position,unit_number,source_text FROM case_units").fetchall())
        case = json.loads(db.execute("SELECT data_json FROM cases").fetchone()[0])
        fields = {"unit_equipment": '[["257","truck"],["RT20","reefer"]]'}
        tags.validate_unit_edit(case, fields)
        case.update(fields)
        db.execute("BEGIN")
        db.execute("UPDATE cases SET data_json=?", (json.dumps(case),))
        tags.flush(db)
        self.assertEqual(db.execute("SELECT unit_number,equipment_type FROM case_units ORDER BY position").fetchall(),
                         [("257","truck"),("RT20","reefer")])
        self.assertEqual(db.execute("SELECT unit_number FROM cases").fetchone()[0], "257 +rt20")
        db.rollback()
        self.assertEqual(db.execute("SELECT equipment_type FROM case_units").fetchall(), [("",),("",)])

    def test_equipment_validation(self):
        case = {"unit_number":"257 + rt20", "vehicle_type":"truck"}
        self.assertEqual(tags.equipment_map(case), {"257":"", "RT20":""})
        self.assertEqual(tags.equipment_map(dict(case, unit_number="257")), {"257":"truck"})
        for fields in ({"unit_number":"rt20 + RT20"}, {"unit_number":""},
                       {"unit_equipment":'[["RT20","reefer"]]'},
                       {"unit_equipment":'[["257","truck"],["RT20","car"]]'}):
            with self.assertRaises(ValueError):
                tags.validate_unit_edit(case, fields)
        fields = {"unit_number":"RT20","unit_equipment":'[["RT20","reefer"]]'}
        tags.validate_unit_edit(case, fields)
        self.assertEqual(fields["vehicle_type"],"reefer")
