from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from backend.storage import db, migration_guard as guard

class MigrationGuardTests(unittest.TestCase):
    def test_rehearsal_and_rollback(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)
            conn,_=db._ensure_ready(path)
            case={"id":"case-1","status":"closed","amount":"450$","shop_info":"Shop","workspace_notes":[{"id":"n1","text":"Original"}]}
            conn.execute("INSERT INTO cases(id,status,data_json,amount) VALUES(?,?,?,?)",("case-1","closed",json.dumps(case),"450$"))
            conn.close()
            self.assertEqual(guard.rehearsal(path)["cents_after"],45000)
            original=db._migrate_live_board_schema
            def destructive(conn):
                original(conn)
                conn.execute("UPDATE cases SET amount='',data_json=json_set(data_json,'$.amount','')")
            with patch.object(db,"_migrate_live_board_schema",side_effect=destructive):
                with self.assertRaises(guard.MigrationSafetyError):
                    guard.rehearsal(path)
                with self.assertRaises(guard.MigrationSafetyError):
                    db._ensure_ready(path,force_migrations=True)
            with closing(sqlite3.connect(path/"kurtex.sqlite3")) as conn:
                self.assertEqual(conn.execute("SELECT amount FROM cases").fetchone()[0],"450$")
                self.assertEqual(guard.capture(conn)["cents"],45000)

    def test_per_case_guard_rejects_equal_total_swap(self):
        def record(amount):
            return (amount,"",100,None,{},set())
        before={"cases":{"a":record("100"),"b":record("200")},"children":{},"audit":{},"cents":200}
        after={"cases":{"a":record("200"),"b":record("100")},"children":{},"audit":{},"cents":200}
        with self.assertRaises(guard.MigrationSafetyError):
            guard.validate(before,after)

    def test_deleted_case_and_note_detection(self):
        before={"cases":{"a":("","",0,None,{"n":"original"},{"f"})},"children":{},"audit":{},"cents":0}
        after={"cases":{},"children":{},"audit":{},"cents":0}
        with self.assertRaises(guard.MigrationSafetyError):
            guard.validate(before,after)
        after["cases"]["a"]=("","",0,None,{},{"f"})
        with self.assertRaises(guard.MigrationSafetyError):
            guard.validate(before,after)
