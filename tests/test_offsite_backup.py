import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from backend.storage import offsite_backup as b

class FakeStore:
    def __init__(self):
        self.objects={}
        self.retention={}
    def put_object(self,**kw):
        self.objects[kw["Key"]]=kw["Body"].read()
        if "ObjectLockMode" in kw:
            self.retention[kw["Key"]]={"Mode":kw["ObjectLockMode"],"RetainUntilDate":kw["ObjectLockRetainUntilDate"]}
    def get_object(self,**kw):
        return {"Body":io.BytesIO(self.objects[kw["Key"]])}
    def get_object_retention(self,**kw):
        return {"Retention":self.retention[kw["Key"]]}

class OffsiteBackupTests(unittest.TestCase):
    def test_envelope_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            source=p/"source";source.write_bytes(os.urandom(1024*1024+51))
            encrypted=p/"encrypted";key=os.urandom(32)
            sha,size=b.encrypt(source,encrypted,key,"object")
            self.assertEqual(size,source.stat().st_size)
            self.assertEqual(b.decrypt(encrypted,p/"restored",key,"object",sha),sha)
            self.assertEqual(source.read_bytes(),(p/"restored").read_bytes())
            with self.assertRaises(FileExistsError):
                b.decrypt(encrypted,p/"restored",key,"object")
            for wrong_key,wrong_name in ((os.urandom(32),"object"),(key,"different")):
                with self.assertRaises(Exception):
                    b.decrypt(encrypted,p/"rejected",wrong_key,wrong_name)
                self.assertFalse((p/"rejected").exists())
            data=bytearray(encrypted.read_bytes());data[-20]^=1;encrypted.write_bytes(data)
            with self.assertRaises(Exception):
                b.decrypt(encrypted,p/"rejected",key,"object")
            self.assertFalse((p/"rejected").exists())

    def test_verified_upload_and_incremental_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);folder=p/"workspace_uploads"/"case-1";folder.mkdir(parents=True)
            source=folder/"file.pdf";source.write_bytes(b"example")
            store=FakeStore();key=os.urandom(32)
            first=b.attachment_batch(p,store,"bucket",key,90)
            self.assertEqual(first["copied"],1)
            self.assertEqual(first["pending"],0)
            self.assertEqual(len(store.objects),1)
            name=next(iter(store.objects))
            self.assertEqual(store.retention[name]["Mode"],"COMPLIANCE")
            encrypted=p/"remote.enc";encrypted.write_bytes(store.objects[name])
            b.decrypt(encrypted,p/"recovered",key,name)
            self.assertEqual((p/"recovered").read_bytes(),b"example")
            self.assertEqual(b.attachment_batch(p,store,"bucket",key,90)["copied"],0)
            source.write_bytes(b"updated version")
            self.assertEqual(b.attachment_batch(p,store,"bucket",key,90)["copied"],1)
            self.assertEqual(len(store.objects),2)
            self.assertEqual(source.read_bytes(),b"updated version")

    def test_key_validation(self):
        with patch.dict(os.environ,{"KURTEX_OFFSITE_ENCRYPTION_KEY":"bad"}):
            with self.assertRaises(RuntimeError):b.key_from_env()
        with patch.dict(os.environ,{"KURTEX_OFFSITE_ENCRYPTION_KEY":"ab"*32}):
            self.assertEqual(len(b.key_from_env()),32)

    def test_bucket_only_original_and_preview_filter(self):
        class Source:
            def get_paginator(self,name):return self
            def paginate(self,**kw):
                return [{"Contents":[{"Key":"workspace/v1/case-2/original.pdf","Size":7,"ETag":"a","LastModified":"now"},{"Key":"workspace/v1/case-2/original.pdf.thumb.webp","Size":7}]}]
            def get_object(self,**kw):return {"Body":io.BytesIO(b"example")}
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);store=FakeStore();source=Source();key=os.urandom(32)
            first=b.bucket_attachment_batch(p,source,"source",store,"target",key,90)
            self.assertEqual(first["copied"],1)
            self.assertEqual(len(store.objects),1)
            self.assertEqual(b.bucket_attachment_batch(p,source,"source",store,"target",key,90)["copied"],0)
            self.assertEqual(b.bucket_attachment_batch(p,source,"source",store,"target",os.urandom(32),90)["copied"],1)
            self.assertEqual(len(store.objects),2)
