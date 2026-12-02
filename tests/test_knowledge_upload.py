"""Reference uploads: retry safety and validation."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from api import server

class KnowledgeUploadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(server, "AI_KNOWLEDGE_FILE", Path(tmp.name) / "knowledge.json")
        p.start()
        self.addCleanup(p.stop)
        self.client = server.app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": 123, "role": "developer"}

    def upload(self, data, name="manual.txt"):
        return self.client.post("/api/ai/knowledge/upload",
                                data={"file": (io.BytesIO(data), name)})

    def test_duplicate_bytes_are_not_added_twice(self):
        first = self.upload(b"Verified reference")
        self.assertEqual(first.status_code, 201)
        again = self.upload(b"Verified reference", "renamed.txt")
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.get_json()["duplicate"])
        self.assertEqual(first.get_json()["id"], again.get_json()["id"])
        self.assertEqual(len(server._read_ai_knowledge()), 1)

    def test_empty_and_unsupported_rejected(self):
        self.assertEqual(self.upload(b"").status_code, 400)
        self.assertEqual(self.upload(b"text", "manual.exe").status_code, 400)

    def test_truncation_is_disclosed(self):
        res = self.upload(b"a" * 150001)
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.get_json()["truncated"])
        self.assertEqual(len(res.get_json()["content"]), 150000)

    def test_corrupt_library_not_overwritten(self):
        server.AI_KNOWLEDGE_FILE.write_text("broken", encoding="utf-8")
        self.assertEqual(self.upload(b"new reference").status_code, 503)
        self.assertEqual(server.AI_KNOWLEDGE_FILE.read_text(), "broken")

    def test_original_download_and_delete(self):
        res=self.upload(b"Reference original")
        self.assertEqual(res.status_code,201)
        item=res.get_json()
        self.assertTrue(item["has_original"])
        url="/api/ai/knowledge/"+item["id"]+"/original"
        original=self.client.get(url)
        self.assertEqual(original.status_code,200)
        self.assertEqual(original.data,b"Reference original")
        original.close()
        self.assertEqual(self.client.delete("/api/ai/knowledge/"+item["id"]).status_code,200)
        self.assertEqual(self.client.get(url).status_code,404)

    def test_legacy_exact_reupload_restores_original(self):
        import uuid
        item={"id":uuid.uuid4().hex,"title":"manual.txt","source":"file","content":"Old reference"}
        server._write_ai_knowledge([item])
        res=self.upload(b"Old reference")
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.get_json()["id"],item["id"])
        self.assertTrue(res.get_json()["has_original"])
        self.assertEqual(len(server._read_ai_knowledge()),1)
