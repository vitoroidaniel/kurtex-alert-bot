import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from scripts.audit_parts_recovery import audit

class PartsRecoveryAuditTests(unittest.TestCase):
    def test_read_only_inventory_reports_missing_fields_and_rows(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"copy.db"
            db=sqlite3.connect(path)
            db.execute("CREATE TABLE parts_manual_items(id TEXT,part_number TEXT,part_number_norm TEXT,name TEXT,summary TEXT)")
            db.execute("CREATE TABLE parts_identity_archive(id INTEGER,part_id TEXT,original_json TEXT,reason TEXT,archived_at TEXT)")
            db.execute("INSERT INTO parts_manual_items VALUES(?,?,?,?,?)",("p1","800405","800405","800405",""))
            db.execute("INSERT INTO parts_identity_archive VALUES(?,?,?,?,?)",(1,"p1",json.dumps({"part_number":"800405","part_number_norm":"800405","name":"Bendix Purge Valve","summary":"Old saved description"}),"correction","2026-12-11"))
            db.execute("INSERT INTO parts_identity_archive VALUES(?,?,?,?,?)",(2,"p2",json.dumps({"part_number":"ABC123","part_number_norm":"abc123","name":"Saved part"}),"deletion","2026-12-11"))
            db.commit()
            db.close()
            before=path.read_bytes()
            result=audit(path)
            self.assertEqual(result["current_parts"],1)
            self.assertEqual(result["missing_field_totals"],{"name":1,"summary":1})
            self.assertEqual(result["missing_record_candidates"][0]["id"],"p2")
            self.assertEqual(before,path.read_bytes())
