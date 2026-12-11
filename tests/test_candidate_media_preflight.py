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
        refs={"ai":{digest},"support":set(),"telegram":{str(i) for i in range(40)}}
        report=probe(refs,SimpleNamespace(read=lambda *a:raw),SimpleNamespace(download=download))
        self.assertEqual(len(calls),MAX_SAMPLE)
        self.assertEqual(report["domains"]["telegram"]["references"],40)
        self.assertEqual(report["domains"]["ai"]["readable_checksum_verified"],1)
        self.assertFalse(report["external_attachments_verified"])
