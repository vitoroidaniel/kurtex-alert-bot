import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from backend.storage.upload_stream import measure_upload,save_upload,UploadTooLarge
from backend.storage.object_rehearsal import fingerprint,validate_key

class V2StorageTests(unittest.TestCase):
    def test_bounded_upload_and_atomic_save(self):
        payload=b"a"*700000
        stream=io.BytesIO(payload)
        self.assertEqual(measure_upload(stream,len(payload)),len(payload))
        self.assertEqual(stream.tell(),0)
        with self.assertRaises(UploadTooLarge):
            measure_upload(stream,len(payload)-1)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.pdf"
            save_upload(stream,path,len(payload))
            self.assertEqual(path.read_bytes(),payload)
            with self.assertRaises(OSError):
                save_upload(io.BytesIO(b"x"),Path(tmp)/"bad.pdf",2)
            self.assertFalse((Path(tmp)/"bad.pdf").exists())
            self.assertEqual(list(Path(tmp).glob(".upload-*")),[])
    def test_checksum_and_key_validation(self):
        sha,n=fingerprint(io.BytesIO(b"abc"))
        self.assertEqual((sha,n),(hashlib.sha256(b"abc").hexdigest(),3))
        self.assertEqual(validate_key("rehearsal/v1/"+sha+"/"+sha),"rehearsal/v1/"+sha+"/"+sha)
        with self.assertRaises(ValueError):
            validate_key("../private.pdf")
