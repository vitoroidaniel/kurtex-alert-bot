import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from backend.infrastructure.historical_media_audit import verify,case_refs,load_manifest

class Store:
    def __init__(self,objects):self.objects=objects
    def read(self,key,limit):return self.objects[key]
class Telegram:
    def download(self,key):
        if key!="existing":raise LookupError()
        return b"image","image/png","image.png"

class MediaAuditTests(unittest.TestCase):
    def test_exact_and_missing_objects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            ai=b"AI original";support=b"%PDF-1.7"
            digest=hashlib.sha256(ai).hexdigest();key="a"*40+".pdf"
            manual=b"brake manual";book="c"*32+".pdf"
            originals={"ai-media/"+digest:ai,"feedback_uploads/"+key:support,"ai_knowledge_files/"+book:manual}
            receipts={}
            for name,data in originals.items():
                path=root/name;path.parent.mkdir(exist_ok=True);path.write_bytes(data)
                receipts[name]={"size":len(data),"sha256":hashlib.sha256(data).hexdigest()}
            refs={"ai":{digest},"support":{key},"knowledge":{book},"telegram":{"existing","missing"}}
            store=Store({"ai-media/v1/"+digest:ai,"support/v1/"+key:support,"knowledge/v1/"+book:manual})
            r=verify(refs,root,receipts,store,Telegram())
            self.assertTrue(r["originals_exact"])
            self.assertFalse(r["telegram_access_verified"])
            self.assertFalse(r["external_attachments_verified"])
            self.assertEqual(r["domains"]["telegram"]["retrievable"],1)
            del store.objects["knowledge/v1/"+book]
            self.assertFalse(verify(refs,root,receipts,store,Telegram())["originals_exact"])
            store.objects["support/v1/"+key]=b"changed"
            r=verify(refs,root,receipts,store)
            self.assertEqual(r["domains"]["support"]["destination_missing_or_invalid"],1)
            self.assertEqual(r["domains"]["telegram"]["not_checked"],2)
            (root/("ai-media/"+digest)).write_bytes(b"corrupted")
            self.assertEqual(verify(refs,root,receipts,store)["domains"]["ai"]["source_missing_or_invalid"],1)
    def test_case_formats_and_invalid(self):
        self.assertEqual(list(case_refs(json.dumps({"media":[["photo","existing"],{"kind":"document","file_id":"doc"}]}))),["existing","doc"])
        with self.assertRaises(ValueError):list(case_refs('{"media":[["photo","../bad"]]}'))
    def test_diagnostic_retains_valid_refs_and_counts_unsupported(self):
        issues={}
        raw=json.dumps({"media":[["audio","valid"],["photo","../bad"],None,["photo","valid"]]})
        self.assertEqual(list(case_refs(raw,issues)),["valid","valid"])
        self.assertEqual(issues,{"generic_download_entries":1,"invalid_file_id":1,"invalid_photo_path_like":1,"unsupported_entry_shape":1})
        with self.assertRaises(ValueError):list(case_refs(raw))
    def test_manifest_bound_to_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"manifest.json"
            path.write_text(json.dumps({"format":1,"snapshot_manifest_sha256":"a"*64,"files":[]}))
            sha=hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(load_manifest(path,sha,"a"*64),{})
            with self.assertRaises(ValueError):load_manifest(path,sha,"b"*64)
