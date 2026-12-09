import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from backend.storage import db, recycle_bin, backup_ops

class RecycleTests(unittest.TestCase):
    def test_archive_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{"DATA_DIR":tmp}), patch.object(backup_ops,"DATA",Path(tmp)):
            from backend.storage import case_store
            case={"id":"case-1","status":"reported","opened_at":"2026-12-01T00:00:00Z",
                  "updated_at":"2026-12-01T00:00:00Z","unit_number":"T123",
                  "amount":"450$","description":"Repair", "workspace_notes":[],"workspace_attachments":[]}
            with db.write_tx(tmp) as conn:
                case_store._upsert_case_row(conn,case)
            backup_ops.install_audit()
            with db.write_tx(tmp) as conn:
                raw=conn.execute("SELECT data_json FROM cases WHERE id='case-1'").fetchone()[0]
                recycle_bin.archive(conn,"case-1",raw,"42","Developer")
                conn.execute("DELETE FROM cases WHERE id='case-1'")
                db.append_case_event(conn,"case-1","deleted")
            self.assertEqual(recycle_bin.list_deleted(tmp)[0]["amount"],"450$")
            preview=backup_ops.preview("recycle-bin","case-1","deleted_case")
            with patch.object(backup_ops,"run_backup",return_value="verified"):
                backup_ops.apply_restore("recycle-bin","case-1","deleted_case",preview["revision"],preview["checksum"],{"id":42,"name":"Dev"})
            self.assertEqual(recycle_bin.list_deleted(tmp),[])
            with db.read_conn(tmp) as conn:
                self.assertEqual(backup_ops.live_case(conn,"case-1")[0]["amount"],"450$")
            with self.assertRaises(ValueError):
                case_store._save(case_store.CASES_FILE,[])
            with db.read_conn(tmp) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM cases").fetchone()[0],1)

    def test_archive_rolls_back_with_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                with db.write_tx(tmp) as conn:
                    recycle_bin.archive(conn,"a",json.dumps({"id":"a","amount":"100"}),"1","Dev")
                    raise RuntimeError("abort")
            self.assertEqual(recycle_bin.list_deleted(tmp),[])
