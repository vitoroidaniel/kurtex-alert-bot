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

    def test_legacy_folder_alias_and_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"ai_media").mkdir();(root/"feedback_uploads").mkdir()
            data=b"legacy";digest=hashlib.sha256(data).hexdigest()
            (root/"ai_media"/digest).write_bytes(data)
            self.assertEqual(inventory(root,"a"*64)["files"][0]["path"],"ai-media/"+digest)
            (root/"ai-media").mkdir()
            with self.assertRaises(ValueError):inventory(root,"a"*64)

    def test_knowledge_originals_are_listed_when_there_are_any(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/"ai_media").mkdir();(root/"feedback_uploads").mkdir()
            self.assertEqual(inventory(root,"a"*64)["files"],[])
            folder=root/"ai_knowledge_files";folder.mkdir()
            (folder/("c"*32+".pdf")).write_bytes(b"manual")
            self.assertEqual(inventory(root,"a"*64)["files"][0]["path"],"ai_knowledge_files/"+"c"*32+".pdf")
            (folder/"notes.txt").write_bytes(b"unknown")
            with self.assertRaises(ValueError):inventory(root,"a"*64)
