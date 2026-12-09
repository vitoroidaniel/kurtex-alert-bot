from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend.storage import backup_ops as ops

class BackupOperationsTests(unittest.TestCase):
    def test_retention_keeps_latest_hourly_daily_weekly_and_deployments(self):
        now = datetime(2026,12,9,21,tzinfo=timezone.utc)
        def point(name, age, reason="hourly"):
            return {"prefix":name,"created_at":(now-age).isoformat(),"reason":reason}
        points = [
            point("new",timedelta(hours=1)),
            point("recent",timedelta(hours=47)),
            point("daily-new",timedelta(days=5,hours=1)),
            point("daily-old",timedelta(days=5,hours=2)),
            point("weekly-new",timedelta(days=40,hours=1)),
            point("weekly-old",timedelta(days=40,hours=2)),
            point("deployment",timedelta(days=88),"pre-start"),
            point("old",timedelta(days=100)),
        ]
        self.assertEqual(ops.retention_keep(points,now),
            {"new","recent","daily-new","weekly-new","deployment"})
        self.assertEqual(ops.retention_keep([points[-1]],now),{"old"})

    def test_retention_refuses_stale_or_unverified_latest(self):
        now=datetime(2026,12,9,21,tzinfo=timezone.utc)
        stale=[{"prefix":"stale","created_at":(now-timedelta(hours=3)).isoformat(),"reason":"hourly"}]
        with patch.object(ops,"client",return_value=(None,"bucket")), patch.object(ops,"list_points",return_value=stale), patch.object(ops,"now",return_value=now), patch.object(ops,"verify_point") as verify:
            self.assertEqual(ops.retention(),0)
            verify.assert_not_called()

    def test_audit_records_previous_and_new_amount_and_refuses_deletion(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ops,"DATA",Path(folder)):
            path=Path(folder)/"kurtex.sqlite3"
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE cases(id TEXT PRIMARY KEY,amount TEXT,data_json TEXT,updated_at TEXT)")
                conn.execute("INSERT INTO cases VALUES(?,?,?,?)",("one","100",json.dumps({"amount":"100"}),"start"))
                conn.commit()
            ops.install_audit()
            with closing(sqlite3.connect(path)) as conn:
                updated={"amount":"", "workspace_history":[{"created_at":"new","author_id":"42"}]}
                conn.execute("UPDATE cases SET data_json=?,updated_at=? WHERE id='one'",(json.dumps(updated),"new"))
                conn.execute("UPDATE cases SET amount='' WHERE id='one'")
                conn.commit()
                rows=conn.execute("SELECT event,before_json,after_json,actor_id FROM financial_audit ORDER BY id").fetchall()
                self.assertEqual(rows[0][0],"baseline")
                self.assertEqual(rows[1][0],"update")
                self.assertEqual(json.loads(rows[1][1])["amount"],"100")
                self.assertEqual(json.loads(rows[1][2])["amount"],"")
                self.assertEqual(rows[1][3],"42")
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("DELETE FROM financial_audit")
                conn.rollback()
            ops.install_audit()

    def test_expense_recovery_does_not_erase_existing_costs(self):
        with self.assertRaises(ValueError):
            ops.select_fields({"amount":""},"expenses")
        value=ops.select_fields({"amount":"$125.50","shop_info":"Shop"},"expenses")
        self.assertEqual(value["amount"],"125.50")
        self.assertEqual(value["expenses"][0]["amount"],"125.50")
        self.assertEqual(value["expenses"][0]["shop"],"Shop")
        self.assertEqual(set(value),set(ops.FIELDS["expenses"]))

    def test_selective_restore_preserves_unrelated_case_and_rejects_stale_preview(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ops,"DATA",Path(folder)), patch.dict(os.environ,{"DATA_DIR":folder}):
            from backend.storage import db, case_store
            data_dir=Path(folder)
            case={"id":"case-1","status":"reported","opened_at":"2026-12-01T00:00:00Z",
                  "updated_at":"2026-12-01T00:00:00Z","unit_number":"T123","amount":"",
                  "issue_text":"Keep this issue","shop_info":"","workspace_history":[]}
            with db.write_tx(data_dir) as conn:
                case_store._upsert_case_row(conn,case)
            ops.install_audit()
            historical={"id":"case-1","amount":"425.25","shop_info":"Original shop","issue_text":"Old issue"}
            actor={"id":42,"name":"Developer"}
            with patch.object(ops,"historical_case",return_value=(historical,"checksum")), patch.object(ops,"run_backup",return_value="rollback") as make_backup:
                result=ops.preview("point","case-1","expenses")
                self.assertEqual(result["backup"]["amount"],"425.25")
                self.assertEqual(ops.apply_restore("point","case-1","expenses",result["revision"],result["checksum"],actor),{"changed":True})
                make_backup.assert_called_once_with("manual")
                with db.read_conn(data_dir) as conn:
                    restored,_=ops.live_case(conn,"case-1")
                    self.assertEqual(restored["amount"],"425.25")
                    self.assertEqual(restored["issue_text"],"Keep this issue")
                    self.assertEqual(restored["unit_number"],"T123")
                    self.assertEqual(restored["expenses"][0]["amount"],"425.25")
                    self.assertEqual(conn.execute("SELECT amount FROM cases WHERE id='case-1'").fetchone()[0],"425.25")
                self.assertTrue(any(r["event"]=="restore:expenses" and r["actor_id"]=="42" for r in ops.audit("case-1")))
                with self.assertRaises(ValueError):
                    ops.apply_restore("point","case-1","expenses",result["revision"],result["checksum"],actor)
                with self.assertRaises(ValueError):
                    ops.apply_restore("point","case-1","expenses",result["revision"],"invalid",actor)

    def test_restore_deleted_case_and_refuse_duplicate(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ops,"DATA",Path(folder)), patch.dict(os.environ,{"DATA_DIR":folder}):
            from backend.storage import db
            path=Path(folder)
            with db.write_tx(path) as conn:
                db.append_case_event(conn,"deleted-1","deleted",created_at="2026-12-09")
            ops.install_audit()
            saved={"id":"deleted-1","status":"done","amount":"450$","unit_number":"T450","issue_text":"Recovered issue",
                   "workspace_notes":[{"id":"n-1","text":"Original note"}],"workspace_history":[]}
            actor={"id":42,"name":"Developer"}
            with patch.object(ops,"historical_case",return_value=(saved,"hash")), patch.object(ops,"run_backup",return_value="rollback"):
                p=ops.preview("point","deleted-1","deleted_case")
                self.assertEqual(p["revision"],"deleted")
                self.assertTrue(ops.apply_restore("point","deleted-1","deleted_case",p["revision"],p["checksum"],actor)["changed"])
                with db.read_conn(path) as conn:
                    case,_=ops.live_case(conn,"deleted-1")
                    self.assertEqual(case["amount"],"450$")
                    self.assertEqual(conn.execute("SELECT body FROM case_notes WHERE id='n-1'").fetchone()[0],"Original note")
                with self.assertRaises(ValueError):
                    ops.apply_restore("point","deleted-1","deleted_case",p["revision"],p["checksum"],actor)

    def test_database_expense_constraints(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ops,"DATA",Path(folder)):
            path=Path(folder)/"kurtex.sqlite3"
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE cases(id TEXT PRIMARY KEY,amount TEXT,data_json TEXT,updated_at TEXT)")
                conn.execute("INSERT INTO cases VALUES(?,?,?,?)",("one","450$",json.dumps({"amount":"450$"}),"start"))
                conn.commit()
            ops.install_audit()
            with closing(sqlite3.connect(path)) as conn:
                for invalid in ("-5","NaN","1.2.3","123.456","10000001","20USD"):
                    with self.assertRaises(sqlite3.IntegrityError):
                        conn.execute("UPDATE cases SET data_json=? WHERE id='one'",(json.dumps({"expenses":[{"type":"Other","amount":invalid}]}),))
                conn.execute("UPDATE cases SET data_json=? WHERE id='one'",(json.dumps({"amount":"450$","expenses":[{"type":"Other","amount":"450.00"}]}),))
                conn.commit()
                self.assertEqual(conn.execute("SELECT json_extract(data_json,'$.expenses[0].amount') FROM cases").fetchone()[0],"450.00")

    def test_field_groups_exclude_case_identity_and_notes(self):
        data=ops.select_fields({"unit_number":"123","vehicle_type":"truck","id":"wrong","workspace_notes":[1]},"equipment")
        self.assertEqual(data,{"unit_number":"123","vehicle_type":"truck"})

if __name__ == "__main__":
    unittest.main()
