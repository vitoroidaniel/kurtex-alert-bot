"""Native workspace original storage: no persistent local files or SQLite mirror.

An original is verified in the bucket before the case metadata transaction.
A database failure leaves an unreferenced object for later reconciliation;
never delete an object automatically after an ambiguous database commit.
"""
import hashlib
import mimetypes
import tempfile
from pathlib import Path
from backend.storage import attachment_bucket as s3


class NativeAttachmentBucket:
    def direct_enabled(self):
        return s3.direct_enabled()

    def signed_upload(self, ident, size):
        return s3.signed_upload(ident,size)

    def staged_bytes(self, ident, size, checksum):
        with tempfile.TemporaryDirectory(prefix="kurtex-stage-") as root:
            path = Path(root)/"original"
            s3.fetch_staged(ident,size,checksum,path)
            return path.read_bytes()

    def put_verified(self, case_id, filename, data):
        if not s3.enabled():
            raise RuntimeError("Attachment bucket is disabled")
        object_key = s3.key(case_id,filename)
        checksum = s3._verified_put(object_key,data,mimetypes.guess_type(filename)[0] or "application/octet-stream")
        body = s3.client().get_object(Bucket=s3.bucket(),Key=object_key)["Body"]
        actual = hashlib.sha256()
        size = 0
        try:
            for chunk in body.iter_chunks(256*1024):
                size += len(chunk)
                if size > len(data):
                    raise IOError("Original size mismatch")
                actual.update(chunk)
        finally:
            body.close()
        if size != len(data) or actual.hexdigest() != checksum:
            raise IOError("Original checksum mismatch")

    def signed_read(self, case_id, filename, mime, name, *, thumbnail=False, preview=False, inline=False):
        return s3.signed_read(case_id,filename,mime,name,thumbnail=thumbnail,preview=preview,inline=inline)
