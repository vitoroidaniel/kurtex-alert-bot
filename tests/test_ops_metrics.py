import tempfile
import unittest
from backend.core import ops_metrics as m
from backend.storage import db

class OpsMetricsTests(unittest.TestCase):
    def test_metrics_and_release_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            m.request_sample("sample_endpoint",200,.1)
            m.request_sample("sample_endpoint",500,.3)
            m.db_sample("wait",.01)
            m.db_sample("lock",.02,locked=True)
            with db.write_tx(tmp) as conn:
                conn.execute("SELECT 1")
            with db.read_conn(tmp) as conn:
                conn.execute("SELECT 1")
            m.release_record(tmp,"backup verified")
            m.release_record(tmp,"migration passed",{"cases_before":2,"cases_after":2})
            metrics=m.collect(tmp)
            endpoint=next(x for x in metrics["endpoints"] if x["endpoint"]=="sample_endpoint")
            self.assertEqual(endpoint["count"],2)
            self.assertEqual(endpoint["errors"],1)
            self.assertEqual(endpoint["p95_ms"],300)
            self.assertGreaterEqual(metrics["sqlite"]["lock_errors"],1)
            self.assertGreaterEqual(metrics["sqlite"]["writes"]["count"],1)
            self.assertGreaterEqual(metrics["sqlite"]["reads"]["count"],1)
            self.assertEqual(m.release_status(tmp)["latest"]["stage"],"migration passed")
            self.assertEqual(len(m.release_status(tmp)["events"]),2)
