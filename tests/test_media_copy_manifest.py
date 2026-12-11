import hashlib
import tempfile
import unittest
from pathlib import Path
from backend.infrastructure.media_copy_manifest import inventory

class ManifestTests(unittest.TestCase):
    def test_manifest_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"ai-media").mkdir();(root/"feedback_uploads").mkdir()
            raw=b"original";sha=hashlib.sha256(raw).hexdigest()
            (root/"ai-media"/sha).write_bytes(raw)
            (root/"feedback_uploads"/("a"*40+".pdf")).write_bytes(b"%PDF-fixture")
            result=inventory(root,"b"*64)
            self.assertEqual(len(result["files"]),2)
            self.assertEqual(result["snapshot_manifest_sha256"],"b"*64)
            (root/"ai-media"/sha).write_bytes(b"corrupt")
            with self.assertRaises(ValueError):inventory(root,"b"*64)
