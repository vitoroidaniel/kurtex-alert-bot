import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from backend.infrastructure.verified_media_transfer import transfer
class Store:
    def __init__(self):
        self.items={};self.calls=[];self.name="fixture";self.client=SimpleNamespace(put_object=self.put)
    def read(self,key,limit):
        if key not in self.items:raise FileNotFoundError()
        return self.items[key]
    def put(self,**kwargs):
        assert kwargs["IfNoneMatch"]=="*"
        key=kwargs["Key"]
        if key in self.items:raise RuntimeError("exists")
        self.calls.append(key);self.items[key]=kwargs["Body"]
class TransferTests(unittest.TestCase):
    def test_plan_copy_repeat_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/"feedback_uploads").mkdir()
            name="a"*40+".pdf";path="feedback_uploads/"+name
            data=b"%PDF-original";(root/path).write_bytes(data)
            receipts={path:{"size":len(data),"sha256":hashlib.sha256(data).hexdigest()}}
            store=Store()
            self.assertEqual(transfer(root,receipts,store)["counts"]["would_copy"],1)
            self.assertEqual(store.calls,[])
            self.assertTrue(transfer(root,receipts,store,apply=True)["passed"])
            self.assertEqual(transfer(root,receipts,store,apply=True)["counts"]["verified_existing"],1)
            self.assertEqual(len(store.calls),1)
            store.items["support/v1/"+name]=b"different"
            result=transfer(root,receipts,store,apply=True)
            self.assertFalse(result["passed"])
            self.assertEqual(result["counts"]["conflicts"],1)
            self.assertEqual(store.items["support/v1/"+name],b"different")

    def test_knowledge_originals_get_the_key_the_application_reads(self):
        from backend.infrastructure.native_providers import KnowledgeFiles
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);name="c"*32+".pdf";path="ai_knowledge_files/"+name
            (root/"ai_knowledge_files").mkdir();(root/path).write_bytes(b"manual")
            store=Store()
            receipts={path:{"size":6,"sha256":hashlib.sha256(b"manual").hexdigest()}}
            self.assertTrue(transfer(root,receipts,store,apply=True)["passed"])
            self.assertEqual(KnowledgeFiles(store).read({"file":name}),(b"manual",".pdf"))
