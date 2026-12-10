import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from backend.storage.document_state import DocumentState,StateImportError
from backend.storage import db

class DocumentStateTests(unittest.TestCase):
    def test_import_concurrency_and_rollback(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/"knowledge_notes.json"
            original='[{"id":"old","note":"preserve"}]'
            path.write_text(original)
            store=DocumentState(root,"knowledge-notes",path,list)
            self.assertEqual(store.read(),json.loads(original))
            def add(i):
                with store.edit() as items:items.append({"id":str(i)})
            with ThreadPoolExecutor(max_workers=8) as pool:list(pool.map(add,range(30)))
            self.assertEqual(len(store.read()),31)
            try:
                with store.edit() as items:
                    items.clear()
                    raise RuntimeError("rollback")
            except RuntimeError:pass
            self.assertEqual(len(store.read()),31)
            self.assertEqual(path.read_text(),original)
            self.assertEqual(DocumentState(root,"knowledge-notes",path,list).read(),store.read())
            with db.read_conn(root) as c:
                self.assertEqual(c.execute("SELECT version FROM kv_state WHERE key='document:knowledge-notes'").fetchone()[0],31)

    def test_corrupt_source_never_becomes_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/"state.json"
            store=DocumentState(root,"intelligence-state",path,dict)
            for invalid in ('{broken','[]'):
                path.write_text(invalid)
                with self.assertRaises(StateImportError):store.read()
                with db.read_conn(root) as c:
                    self.assertIsNone(c.execute("SELECT key FROM kv_state WHERE key='document:intelligence-state'").fetchone())
            path.write_text('{"old":{"state":"watching"}}')
            with store.edit() as state:state["new"]={"state":"resolved"}
            self.assertEqual(set(store.read()),{"old","new"})
            self.assertEqual(path.read_text(),'{"old":{"state":"watching"}}')

    def test_missing_file_and_database_authority(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);path=root/"missing.json"
            store=DocumentState(root,"state",path,dict)
            with store.edit() as state:state["new"]=1
            path.write_text('{"stale":2}')
            self.assertEqual(store.read(),{"new":1})
