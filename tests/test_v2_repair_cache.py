import tempfile
import unittest
from pathlib import Path
from backend.storage import db
from backend.core.repair_spend import build_repair_spend,period_bounds
from backend.core.repair_spend_cache import cached_report
from backend.core.case_snapshot import normalize

class V2RepairCacheTests(unittest.TestCase):
    def test_matches_reference_and_invalidates_on_write(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            case={"id":"a","status":"reported","unit_number":"T-42","issue_text":"Air leak","amount":"100","reported_at":"2026-12-02T12:00:00Z"}
            with db.write_tx(path) as conn:
                conn.execute("INSERT INTO cases(id,opened_at,data_json) VALUES(?,?,?)",("a",case["reported_at"],json.dumps(case)))
                db.bump_version(conn,"cases_version")
            start,end=period_bounds("month","2026-12-03")
            first=cached_report(path,start,end,"month","all","real")
            self.assertEqual(first,build_repair_spend([normalize(case)],start,end,"month","all","real"))
            case["amount"]="250"
            with db.write_tx(path) as conn:
                conn.execute("UPDATE cases SET data_json=? WHERE id='a'",(json.dumps(case),))
                db.bump_version(conn,"cases_version")
            self.assertEqual(cached_report(path,start,end,"month","all","real")["summary"]["total_cents"],25000)
