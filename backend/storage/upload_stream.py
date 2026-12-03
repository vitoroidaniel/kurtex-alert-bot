"""Bounded file transfer helpers; local storage remains authoritative."""
import os
from pathlib import Path
import tempfile

CHUNK = 256 * 1024

class UploadTooLarge(ValueError):
    pass

def measure_upload(stream, limit):
    """Validate length without allocating the entire upload; reset before use."""
    count = 0
    stream.seek(0)
    try:
        while True:
            block = stream.read(min(CHUNK, limit-count+1))
            if not block:
                return count
            count += len(block)
            if count > limit:
                raise UploadTooLarge("File exceeds upload limit.")
    finally:
        stream.seek(0)

def save_upload(stream, path, expected):
    """Write atomically, rejecting truncated or changed streams."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".upload-", dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as out:
            remaining = expected
            while remaining:
                chunk = stream.read(min(CHUNK,remaining))
                if not chunk:
                    raise IOError("Upload was truncated.")
                out.write(chunk)
                remaining -= len(chunk)
            if stream.read(1):
                raise IOError("Upload length changed.")
            out.flush()
            os.fsync(out.fileno())
        os.link(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)
