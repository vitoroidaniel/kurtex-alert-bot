import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from backend.storage.upload_stream import measure_upload,save_upload,UploadTooLarge
from backend.storage.object_rehearsal import fingerprint,validate_key,verify_object

class V2StorageTests(unittest.TestCase):
    def test_bounded_upload_and_atomic_save(self):
        payload=b"a"*700000
        stream=io.BytesIO(payload)
        self.assertEqual(measure_upload(stream,len(payload)),len(payload))
        self.assertEqual(stream.tell(),0)
        with self.assertRaises(UploadTooLarge):
            measure_upload(stream,len(payload)-1)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.pdf"
            save_upload(stream,path,len(payload))
            self.assertEqual(path.read_bytes(),payload)
            with self.assertRaises(OSError):
                save_upload(io.BytesIO(b"x"),Path(tmp)/"bad.pdf",2)
            self.assertFalse((Path(tmp)/"bad.pdf").exists())
            self.assertEqual(list(Path(tmp).glob(".upload-*")),[])
    def test_checksum_and_key_validation(self):
        sha,n=fingerprint(io.BytesIO(b"abc"))
        self.assertEqual((sha,n),(hashlib.sha256(b"abc").hexdigest(),3))
        self.assertEqual(validate_key("rehearsal/v1/"+sha+"/"+sha),"rehearsal/v1/"+sha+"/"+sha)
        with self.assertRaises(ValueError):
            validate_key("../private.pdf")

    def test_object_metadata_and_bytes_must_agree(self):
        sha = hashlib.sha256(b"abc").hexdigest()
        key = f"rehearsal/v1/{sha}/{sha}"
        for metadata, size, succeeds in (({"sha256": sha}, 3, True), ({}, 3, False),
                                         ({"sha256": sha}, 4, False)):
            body = io.BytesIO(b"abc")
            s3 = Mock()
            s3.get_object.return_value = {"Body": body, "Metadata": metadata, "ContentLength": size}
            with patch("backend.storage.object_rehearsal.client", return_value=(s3, "private")):
                if succeeds:
                    self.assertEqual(verify_object(key, 3), {"sha256": sha, "size": 3})
                else:
                    with self.assertRaises(RuntimeError):
                        verify_object(key, 3)
            self.assertTrue(body.closed)

    def test_verification_jobs_share_a_stable_key_and_retry_policy(self):
        from rq.exceptions import DuplicateJobError
        from scripts import v2_worker

        key = "rehearsal/v1/" + "a" * 64 + "/" + "b" * 64
        with patch.object(v2_worker, "connection"), patch.object(v2_worker, "Queue") as queue:
            enqueue = queue.return_value.enqueue_call
            enqueue.side_effect = lambda func, **options: Mock(id=options["job_id"])
            job_id = v2_worker.enqueue_verification(key, 10)
            options = enqueue.call_args.kwargs
            self.assertTrue(options["unique"])
            self.assertEqual(options["retry"].max, 3)
            self.assertEqual(options["retry"].intervals, [5, 30, 120])
            self.assertNotIn(key, options["description"])
            enqueue.side_effect = DuplicateJobError
            self.assertEqual(v2_worker.enqueue_verification(key, 10), job_id)
