import hashlib
import unittest
from types import SimpleNamespace
from backend.infrastructure.candidate_media_preflight import probe,MAX_SAMPLE
class PreflightTests(unittest.TestCase):
    def test_probe_bounded_and_never_promotes(self):
        raw=b"fixture"
        digest=hashlib.sha256(raw).hexdigest()
        calls=[]
        def download(key):
            calls.append(key)
            return raw,"application/octet-stream","fixture"
        refs={"ai":{digest},"support":set(),"knowledge":set(),"telegram":{str(i) for i in range(40)}}
        report=probe(refs,SimpleNamespace(read=lambda *a:raw),SimpleNamespace(download=download))
        self.assertEqual(len(calls),MAX_SAMPLE)
        self.assertEqual(report["domains"]["telegram"]["references"],40)
        self.assertEqual(report["domains"]["ai"]["readable_checksum_verified"],1)
        self.assertFalse(report["external_attachments_verified"])

    def test_recycled_originals_and_versions_are_checked(self):
        import json
        import sqlite3
        import tempfile
        from contextlib import closing
        from pathlib import Path
        from backend.infrastructure.attachment_rehearsal_runtime import expected_objects
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            case={"id":"case1","workspace_attachments":[{"blob_id":"now","extension":".png","size":20,
                  "versions":[{"blob_id":"old","size":10}]}]}
            raw=json.dumps(case)
            with closing(sqlite3.connect(root/"kurtex.sqlite3")) as db:
                db.execute("CREATE TABLE cases(id,data_json)")
                db.execute("CREATE TABLE case_recycle_bin(case_id,snapshot_json,sha256)")
                db.execute("INSERT INTO case_recycle_bin VALUES(?,?,?)",("case1",raw,hashlib.sha256(raw.encode()).hexdigest()))
                db.commit()
            with closing(sqlite3.connect(root/"attachment_bucket_migration.sqlite3")) as db:
                db.execute("CREATE TABLE verified(object_key,size,sha256)")
                db.commit()
            expected,_=expected_objects(root)
            self.assertEqual(expected,{"workspace/v1/case1/now.png":20,"workspace/v1/case1/old.png":10})
            with closing(sqlite3.connect(root/"kurtex.sqlite3")) as db:
                db.execute("UPDATE case_recycle_bin SET sha256='invalid'")
                db.commit()
            with self.assertRaisesRegex(ValueError,"checksum mismatch"):
                expected_objects(root)
