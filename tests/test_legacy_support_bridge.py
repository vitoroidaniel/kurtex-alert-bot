import hashlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from scripts.bridge_legacy_support_media import bridge,references
class Missing(Exception):
    response={"Error":{"Code":"NoSuchKey"}}
class Store:
    def __init__(self):self.items={};self.calls=0
    def get_object(self,**kw):
        if kw["Key"] not in self.items:raise Missing()
        raw=self.items[kw["Key"]]
        return {"Body":io.BytesIO(raw),"ContentLength":len(raw),"Metadata":{"sha256":hashlib.sha256(raw).hexdigest()}}
    def put_object(self,**kw):
        assert kw["IfNoneMatch"]=="*" and kw["Key"] not in self.items
        self.items[kw["Key"]]=kw["Body"];self.calls+=1
class BridgeTests(unittest.TestCase):
    def test_readonly_inventory_and_conditional_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);name="a"*40+".pdf";data=b"%PDF-fixture"
            with sqlite3.connect(root/"kurtex.sqlite3") as db:
                db.execute("CREATE TABLE bot_feedback_messages(local_file_key text)")
                db.execute("CREATE TABLE feedback_private_notes(file_key text)")
                db.execute("INSERT INTO bot_feedback_messages VALUES(?)",(name,))
            (root/"feedback_uploads").mkdir();(root/"feedback_uploads"/name).write_bytes(data)
            before=(root/"kurtex.sqlite3").read_bytes()
            refs=references(root);self.assertEqual(refs,{name})
            store=Store()
            self.assertEqual(bridge(root,refs,store,"fixture")["counts"]["would_copy"],1)
            self.assertEqual(store.calls,0)
            self.assertTrue(bridge(root,refs,store,"fixture",True)["passed"])
            self.assertTrue(bridge(root,refs,store,"fixture",True)["passed"])
            self.assertEqual(store.calls,1)
            store.items["support/v1/"+name]=b"conflict"
            self.assertFalse(bridge(root,refs,store,"fixture",True)["passed"])
            self.assertEqual(store.items["support/v1/"+name],b"conflict")
            self.assertEqual((root/"kurtex.sqlite3").read_bytes(),before)
