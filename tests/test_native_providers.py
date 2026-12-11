import hashlib
import io
import unittest
from backend.infrastructure.native_providers import ObjectStore, ChatMedia, SupportFiles, TelegramProvider

class FakeBucket:
    def __init__(self):self.data={}
    def put_object(self,**kw):self.data[kw["Key"]]=(kw["Body"],kw["Metadata"])
    def get_object(self,**kw):
        raw,meta=self.data[kw["Key"]]
        return dict(Body=io.BytesIO(raw),ContentLength=len(raw),Metadata=meta)
    def head_bucket(self,**kw):pass

class ProviderTests(unittest.TestCase):
    def test_chat_round_trip_and_integrity(self):
        b=FakeBucket();s=ObjectStore(b,"fixture");m=ChatMedia(s)
        key=m.put_blob(b"original")
        self.assertEqual(key,hashlib.sha256(b"original").hexdigest())
        self.assertEqual(m.read_blob(key),b"original")
        b.data["ai-media/v1/"+key]=(b"tampered",{"sha256":key})
        with self.assertRaises(IOError):m.read_blob(key)
    def test_support_round_trip(self):
        s=SupportFiles(ObjectStore(FakeBucket(),"fixture"))
        key=s.put(b"%PDF-1.7","application/pdf")
        self.assertEqual(s.read(key,100),b"%PDF-1.7")
        with self.assertRaises(ValueError):s.read("../private",100)
        with self.assertRaises(OverflowError):s.read(key,2)
    def test_bad_token_rejected(self):
        with self.assertRaises(ValueError):TelegramProvider("bad")
