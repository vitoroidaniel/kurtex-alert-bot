import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.storage import attachment_bucket as storage

class FakeBody(io.BytesIO):
    def iter_chunks(self, size):
        while True:
            chunk=self.read(size)
            if not chunk:return
            yield chunk

class FakeS3:
    def __init__(self):
        self.objects={}
    def put_object(self, Bucket, Key, Body, ContentType, Metadata):
        self.objects[Key]=(bytes(Body),Metadata,ContentType)
    def head_object(self, Bucket, Key):
        data,metadata,mime=self.objects[Key]
        return {"ContentLength":len(data),"Metadata":metadata}
    def get_object(self, Bucket, Key):
        return {"Body":FakeBody(self.objects[Key][0])}
    def generate_presigned_url(self, action, Params, ExpiresIn):
        self.last=(action,Params,ExpiresIn)
        return "https://storage.example/temporary"
class AttachmentBucketTests(unittest.TestCase):
    def setUp(self):
        self.s3=FakeS3()
        self.env=patch.dict(os.environ,{"KURTEX_S3_ENABLED":"1","KURTEX_S3_DIRECT_UPLOAD":"1","KURTEX_S3_BUCKET":"test"})
        self.client=patch.object(storage,"client",return_value=self.s3)
        self.env.start();self.client.start()
        self.addCleanup(self.env.stop);self.addCleanup(self.client.stop)
    def test_key_rejects_traversal(self):
        for case,filename in [("../case","file.pdf"),("case","../file.pdf"),("case","file.pdf/other")]:
            with self.assertRaises(ValueError):storage.key(case,filename)
    def test_original_mirror_verified_and_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"file.txt";data=b"original document";p.write_bytes(data)
            self.assertTrue(storage.mirror("case",p,verify_download=True))
            self.assertEqual(p.read_bytes(),data)
            k=storage.key("case",p.name)
            self.assertEqual(self.s3.objects[k][0],data)
            self.assertEqual(self.s3.objects[k][1]["sha256"],hashlib.sha256(data).hexdigest())
    def test_missing_thumbnail_falls_back(self):
        self.assertIsNone(storage.signed_read("case","file.jpg","image/jpeg","file.jpg",thumbnail=True))
    def test_direct_url_is_size_bound(self):
        storage.signed_upload("a"*32,42)
        action,params,ttl=self.s3.last
        self.assertEqual(action,"put_object")
        self.assertEqual(params["ContentLength"],42)
        self.assertEqual(params["Key"],"workspace/staging/"+"a"*32)
        self.assertLessEqual(ttl,600)
    def test_direct_completion_checks_digest(self):
        data=b"verified";uid="a"*32
        self.s3.objects["workspace/staging/"+uid]=(data,{},"application/octet-stream")
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"file.txt"
            with self.assertRaises(ValueError):storage.fetch_staged(uid,len(data),"0"*64,p)
            self.assertFalse(p.exists())
            storage.fetch_staged(uid,len(data),hashlib.sha256(data).hexdigest(),p)
            self.assertEqual(p.read_bytes(),data)
    def test_disabled_mode_does_not_contact_storage(self):
        with patch.dict(os.environ,{"KURTEX_S3_ENABLED":"0"}):
            self.assertFalse(storage.mirror("case",Path("missing.txt")))
            self.assertIsNone(storage.signed_read("case","file.txt","text/plain","file.txt"))
    def test_image_thumbnail(self):
        from PIL import Image
        src=io.BytesIO();Image.new("RGB",(1800,1200),"red").save(src,"PNG")
        result=storage.preview_bytes(src.getvalue(),".png")
        with Image.open(io.BytesIO(result)) as im:
            self.assertEqual(im.format,"WEBP");self.assertLessEqual(max(im.size),480)
    def test_migration_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"case";p.mkdir();(p/"file.txt").write_bytes(b"hello")
            report=storage.migrate(d)
            self.assertEqual(report["eligible"],1)
            self.assertEqual(report["verified"],0)
            self.assertEqual(self.s3.objects,{})
    def test_upkeep_of_the_worker_service(self):
        from datetime import datetime,timedelta,timezone
        from backend.infrastructure import store_workers
        now=datetime.now(timezone.utc)
        ages={"workspace/staging/"+"a"*32:now-timedelta(days=2),"workspace/staging/"+"b"*32:now,"workspace/cases/case/file.pdf":now-timedelta(days=9)}
        for name in ages:self.s3.objects[name]=(b"x",{},"text/plain")
        class Pages:
            def paginate(_,Bucket,Prefix):yield {"Contents":[{"Key":k,"LastModified":t} for k,t in ages.items() if k.startswith(Prefix)]}
        rules=[]
        self.s3.get_paginator=lambda _:Pages()
        self.s3.delete_object=lambda Bucket,Key:self.s3.objects.pop(Key,None)
        self.s3.put_bucket_cors=lambda **values:rules.append(values)
        step=store_workers.bucket_upkeep()
        with patch.dict(os.environ,{"KURTEX_S3_CORS_ORIGINS":"wrong"}),self.assertLogs(store_workers.log,"WARNING"):step()
        self.assertEqual(sorted(self.s3.objects),["workspace/cases/case/file.pdf","workspace/staging/"+"b"*32,"workspace/system/health"])
        with patch.dict(os.environ,{"KURTEX_S3_CORS_ORIGINS":"https://desktop.example"}):step();step()
        self.assertEqual(len(rules),1)
        names=lambda:[job.name for job in store_workers.jobs(parts=False,ai=None)]
        self.assertEqual(names(),["planned-updates","attachment-bucket"])
        with patch.dict(os.environ,{"KURTEX_S3_ENABLED":"0"}):self.assertEqual(names(),["planned-updates"])
if __name__=="__main__":
    unittest.main()
