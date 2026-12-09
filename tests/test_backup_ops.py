from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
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

    def test_field_groups_exclude_case_identity_and_notes(self):
        data=ops.select_fields({"unit_number":"123","vehicle_type":"truck","id":"wrong","workspace_notes":[1]},"equipment")
        self.assertEqual(data,{"unit_number":"123","vehicle_type":"truck"})

if __name__ == "__main__":
    unittest.main()
