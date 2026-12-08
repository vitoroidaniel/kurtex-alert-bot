import tempfile
import time
import unittest
from unittest.mock import patch

from backend.storage import db, parts_import_jobs as jobs, parts_manual_store as parts


class PersistentImportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.env=patch.dict("os.environ",{"DATA_DIR":self.temp.name})
        self.env.start()
        db.close_all_connections()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(db.close_all_connections)

    def test_queue_survives_connection_close_and_rejects_second_import(self):
        job=jobs.create("101","Agent","Two lists",[{"part_number":"K041771BXW"}],2)
        db.close_all_connections()
        self.assertEqual(jobs.latest("101")["id"],job["id"])
        self.assertIsNone(jobs.latest("102"))
        with self.assertRaises(ValueError):
            jobs.create("102","Other","List",[{"part_number":"ABC123"}])
        ident,lease=jobs.claim()
        self.assertIsNone(jobs.claim())
        with patch("backend.ai.parts_ai_lookup.enrich_part_with_ai",return_value={"draft":{"part_number":"K041771BXW","name":"Slack adjuster"}}):
            jobs.process(ident,lease,None)
        result=jobs.latest("101")
        self.assertEqual((result["status"],result["processed"],result["imported"],result["duplicates"]),("complete",1,1,2))
        self.assertIsNone(parts.get_import_lock())
        self.assertIsNotNone(parts.find_existing_part("K041771BXW"))

    def test_failed_retry_and_stop(self):
        job=jobs.create("101","Agent","List",[{"part_number":"ABC123"}])
        ident,lease=jobs.claim()
        with patch("backend.ai.parts_ai_lookup.enrich_part_with_ai",side_effect=RuntimeError("test failure")):
            jobs.process(ident,lease,None)
        self.assertEqual(jobs.latest("101")["failed"],1)
        retry=jobs.retry("101","Agent",job["id"])
        self.assertNotEqual(retry["id"],job["id"])
        jobs.stop("102",retry["id"])
        self.assertFalse(jobs.latest("101")["stopping"])
        jobs.stop("101",retry["id"])
        ident,lease=jobs.claim()
        jobs.process(ident,lease,None)
        self.assertEqual(jobs.latest("101")["status"],"stopped")

    def test_expired_lease_can_be_reclaimed(self):
        job=jobs.create("101","Agent","List",[{"part_number":"ABC123"}])
        ident,old_lease=jobs.claim()
        with db.write_tx() as conn:
            conn.execute("UPDATE parts_import_jobs SET lease_until=? WHERE id=?",(time.time()-1,ident))
        self.assertEqual(jobs.claim()[0],ident)
        with self.assertRaises(ValueError):
            parts.create_part({"part_number":"ABC123","name":"Part"},import_job=(ident,old_lease,"ABC123"))
        self.assertIsNone(parts.find_existing_part("ABC123"))
