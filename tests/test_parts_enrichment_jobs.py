import tempfile
import unittest
from unittest.mock import patch
from backend.storage import db,parts_enrichment_jobs as jobs

class EnrichmentQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.env=patch.dict("os.environ",{"DATA_DIR":self.temp.name})
        self.env.start()
        db.close_all_connections()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(db.close_all_connections)

    def test_idempotence_ownership_progress_and_result(self):
        ident=jobs.create("agent",{"part_number":"ASYNC-001"})
        self.assertEqual(ident,jobs.create("agent",{"part_number":"ASYNC-001"}))
        self.assertIsNone(jobs.get("other",ident))
        with self.assertRaises(ValueError):
            jobs.create("agent",{"part_number":"ASYNC-002"})
        task=jobs.claim()
        jobs.advance(task[0],task[1],"identity",{"name":"Valve"})
        self.assertEqual(jobs.get("agent",ident)["progress"]["name"],"Valve")
        db.close_all_connections()
        self.assertIsNone(jobs.claim())
        with patch("backend.ai.parts_ai_lookup.enrich_part_with_ai",return_value={"draft":{"name":"Valve"}}):
            jobs.process(task,None)
        self.assertEqual(jobs.get("agent",ident)["result"]["draft"]["name"],"Valve")

    def test_cancel_does_not_write_result(self):
        ident=jobs.create("agent",{"part_number":"ASYNC-003"})
        task=jobs.claim()
        jobs.cancel("other",ident)
        self.assertEqual(jobs.get("agent",ident)["status"],"running")
        jobs.cancel("agent",ident)
        with self.assertRaises(InterruptedError):
            jobs.advance(task[0],task[1],"photos")
        with patch("backend.ai.parts_ai_lookup.enrich_part_with_ai",return_value={"draft":{"name":"Valve"}}):
            jobs.process(task,None)
        self.assertEqual(jobs.get("agent",ident)["status"],"cancelled")
