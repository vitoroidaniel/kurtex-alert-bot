"""Knowledge document import, concurrent mutation, rollback and index recovery."""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
import unittest
from unittest.mock import Mock

from backend.storage.ai_knowledge_documents import KnowledgeDocuments
from backend.storage.document_state import StateImportError


class KnowledgeDocumentsTests(unittest.TestCase):
    def test_import_edit_and_concurrent_writers(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "ai_maintenance_knowledge.json"
            raw = '[{"id":"old","content":"Original café"}]'
            legacy.write_text(raw, encoding="utf-8")
            index = Mock()
            def store():
                return KnowledgeDocuments(root, legacy, index, logging.getLogger(__name__), Lock())
            self.assertEqual(store().read()[0]["id"], "old")
            def append(i):
                with store().edit() as items:
                    items.append({"id":str(i),"content":"synthetic"})
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(append, range(12)))
            self.assertEqual({item["id"] for item in store().read()}, {"old", *map(str,range(12))})
            self.assertEqual(legacy.read_text(encoding="utf-8"), raw)
            with self.assertRaises(RuntimeError):
                with store().edit() as items:
                    items.clear()
                    raise RuntimeError("synthetic rollback")
            self.assertEqual(len(store().read()),13)
            index.sync.side_effect = RuntimeError("derived index unavailable")
            with store().edit() as items:
                items.append({"id":"saved"})
            self.assertEqual(len(store().read()),14)

    def test_corrupt_legacy_is_not_replaced_with_empty(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "ai_maintenance_knowledge.json"
            legacy.write_text("invalid", encoding="utf-8")
            store = KnowledgeDocuments(root, legacy, Mock(), logging.getLogger(__name__), Lock())
            with self.assertRaises(StateImportError):
                store.read()
            self.assertEqual(legacy.read_text(), "invalid")


if __name__ == "__main__":
    unittest.main()
