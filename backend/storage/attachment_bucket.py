"""Optional S3 mirror for workspace attachments. SQLite remains authoritative.
Local originals are retained during migration and rollout. No bucket deletion here.
"""
import hashlib
import io
import logging
import os
import re
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)
PREFIX = "workspace/v1"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic"}

def enabled():
    return os.getenv("KURTEX_S3_ENABLED", "0") == "1"

@lru_cache(maxsize=1)
def client():
    import boto3
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=os.environ["KURTEX_S3_ENDPOINT"],
        region_name=os.getenv("KURTEX_S3_REGION", "auto"),
        aws_access_key_id=os.environ["KURTEX_S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["KURTEX_S3_SECRET_KEY"],
        config=Config(signature_version="s3v4", connect_timeout=4, read_timeout=15,
                      retries={"max_attempts": 2, "mode": "standard"},
                      s3={"addressing_style":{"virtual-host":"virtual","virtual_host":"virtual"}.get(os.getenv("KURTEX_S3_ADDRESSING","virtual"),os.getenv("KURTEX_S3_ADDRESSING","virtual"))},
                      request_checksum_calculation="when_required",response_checksum_validation="when_required"))

def bucket():
    return os.environ["KURTEX_S3_BUCKET"]

def key(case_id, filename):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(case_id)) or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9]+", str(filename)):
        raise ValueError("Invalid attachment path")
    return f"{PREFIX}/{case_id}/{filename}"

def digest(data):
    return hashlib.sha256(data).hexdigest()

def _verified_put(object_key, data, mime):
    s3 = client()
    sha = digest(data)
    s3.put_object(Bucket=bucket(), Key=object_key, Body=data, ContentType=mime,
                  Metadata={"sha256":sha})
    head = s3.head_object(Bucket=bucket(), Key=object_key)
    if head["ContentLength"] != len(data) or head.get("Metadata", {}).get("sha256") != sha:
        raise IOError("Bucket object verification failed")
    return sha

def preview_bytes(data, ext, max_edge=480):
    from PIL import Image, ImageOps
    ext = ext.lower()
    if ext in IMAGE_EXT:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 40_000_000:
                raise ValueError("Image exceeds preview pixel limit")
            image = ImageOps.exif_transpose(image)
            image.thumbnail((max_edge,max_edge))
            out = io.BytesIO()
            image.convert("RGB").save(out, "WEBP", quality=76, method=3)
            return out.getvalue()
    if ext == ".pdf":
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(data)
        try:
            page = doc[0]
            try:
                w,h = page.get_size()
                bitmap = page.render(scale=min(max_edge/max(w,h),1.5))
                try:
                    out=io.BytesIO()
                    bitmap.to_pil().convert("RGB").save(out,"WEBP",quality=78)
                    return out.getvalue()
                finally:
                    bitmap.close()
            finally:
                page.close()
        finally:
            doc.close()
    return None

def video_thumbnail(path):
    """Bounded local video frame extraction; never fetch external media URLs."""
    import subprocess
    import tempfile
    import imageio_ffmpeg
    with tempfile.TemporaryDirectory() as d:
        out=Path(d)/"poster.webp"
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(),"-nostdin","-v","error",
            "-protocol_whitelist","file,pipe","-threads","1","-i",str(path),
            "-frames:v","1","-vf","scale=480:480:force_original_aspect_ratio=decrease",
            "-c:v","libwebp","-quality","76","-y",str(out)],
            timeout=20,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
        return out.read_bytes()

def mirror(case_id, path, mime="application/octet-stream", *, verify_download=False):
    """Copy bytes, confirm metadata/size, optionally verify every downloaded byte."""
    if not enabled():
        return False
    path=Path(path)
    data=path.read_bytes()
    if mime == 'application/octet-stream':
        import mimetypes
        mime=mimetypes.guess_type(path.name)[0] or mime
    object_key=key(case_id,path.name)
    sha=_verified_put(object_key,data,mime)
    if verify_download:
        body=client().get_object(Bucket=bucket(),Key=object_key)["Body"]
        try:
            h=hashlib.sha256()
            for chunk in body.iter_chunks(256*1024):h.update(chunk)
            if h.hexdigest()!=sha:raise IOError("Downloaded SHA256 mismatch")
        finally:
            body.close()
    try:
        preview=video_thumbnail(path) if path.suffix.lower() in {".mp4",".mov",".webm"} else preview_bytes(data,path.suffix)
        if preview:
            _verified_put(object_key+".thumb.webp",preview,"image/webp")
        if path.suffix.lower() in IMAGE_EXT:
            large=preview_bytes(data,path.suffix,max_edge=1600)
            if large:_verified_put(object_key+".preview.webp",large,"image/webp")
    except Exception:
        log.warning("Attachment thumbnail generation failed",exc_info=True)
    return True

def mirror_best_effort(case_id,path,mime="application/octet-stream"):
    if not enabled():
        return False
    try:
        return mirror(case_id,path,mime)
    except Exception:
        log.warning("Attachment bucket unavailable; retaining local original",exc_info=True)
        return False

def signed_read(case_id,filename,mime,download_name,*,thumbnail=False,preview=False,inline=True):
    if not enabled():return None
    try:
        object_key=key(case_id,filename)+(".thumb.webp" if thumbnail else ".preview.webp" if preview else "")
        s3=client()
        s3.head_object(Bucket=bucket(),Key=object_key)
        from urllib.parse import quote
        disposition=("inline" if inline else "attachment")+"; filename*=UTF-8''"+quote(download_name,safe="")
        return s3.generate_presigned_url("get_object",Params={"Bucket":bucket(),"Key":object_key,
            "ResponseContentType":"image/webp" if thumbnail or preview else mime,
            "ResponseContentDisposition":disposition},ExpiresIn=180 if thumbnail or preview else 900)
    except Exception:
        return None


# Bounded worker: uploads commit locally before mirroring; saturation or restart
# is recoverable by rerunning the non-destructive migration command.
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
_executor = ThreadPoolExecutor(max_workers=2,thread_name_prefix="attachment-mirror")
_slots = BoundedSemaphore(24)

def enqueue_mirror(case_id,path):
    if not enabled() or not _slots.acquire(blocking=False):
        return False
    def work():
        try:
            mirror_best_effort(case_id,path)
        finally:
            _slots.release()
    try:
        _executor.submit(work)
        return True
    except RuntimeError:
        _slots.release()
        return False


def migrate(root, *, dry_run=True):
    """Restart-safe copy of current and historical blobs; never delete originals."""
    root=Path(root).resolve()
    counts={"eligible":0,"verified":0,"failed":0}
    for folder in root.iterdir() if root.is_dir() else ():
        if not folder.is_dir() or folder.is_symlink():continue
        for path in folder.iterdir():
            if not path.is_file() or path.is_symlink():continue
            try:
                key(folder.name,path.name)
            except ValueError:
                counts["failed"]+=1
                continue
            counts["eligible"]+=1
            if dry_run:continue
            try:
                if not enabled():raise RuntimeError("S3 storage is disabled")
                if mirror(folder.name,path,verify_download=True):counts["verified"]+=1
            except Exception:
                counts["failed"]+=1
                log.exception("Migration failed for %s/%s",folder.name,path.name)
    return counts


def direct_enabled():
    return enabled() and os.getenv("KURTEX_S3_DIRECT_UPLOAD","0")=="1"

def signed_upload(upload_id,size):
    if not direct_enabled():raise RuntimeError("Direct upload disabled")
    if not re.fullmatch(r"[a-f0-9]{32}",upload_id):raise ValueError("Invalid upload ID")
    return client().generate_presigned_url("put_object",Params={"Bucket":bucket(),
        "Key":"workspace/staging/"+upload_id,"ContentLength":size},ExpiresIn=600)

def fetch_staged(upload_id,size,sha,path):
    """Verify the untrusted staging object before making it visible to SQLite.
    A presigned PUT is replayable until expiry, so never serve staging objects."""
    if not re.fullmatch(r"[a-f0-9]{32}",upload_id):raise ValueError("Invalid upload ID")
    object_key="workspace/staging/"+upload_id
    s3=client()
    head=s3.head_object(Bucket=bucket(),Key=object_key)
    if head["ContentLength"]!=size:raise ValueError("Uploaded size mismatch")
    result=s3.get_object(Bucket=bucket(),Key=object_key)
    body=result["Body"]
    path=Path(path)
    import tempfile
    fd,tmp=tempfile.mkstemp(prefix=".upload-",dir=path.parent)
    try:
        n=0
        h=hashlib.sha256()
        with os.fdopen(fd,"wb") as f:
            for chunk in body.iter_chunks(256*1024):
                n+=len(chunk)
                if n>size:raise ValueError("Uploaded size mismatch")
                h.update(chunk)
                f.write(chunk)
        if n!=size or h.hexdigest()!=sha:raise ValueError("Uploaded checksum mismatch")
        os.replace(tmp,path)
    finally:
        body.close()
        Path(tmp).unlink(missing_ok=True)

def configure_cors(origins):
    origins=[origin.strip() for origin in origins.split(",") if origin.strip()]
    if not origins or any(not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?",o) for o in origins):
        raise ValueError("Use explicit HTTPS frontend origins")
    client().put_bucket_cors(Bucket=bucket(),CORSConfiguration={"CORSRules":[{
        "AllowedOrigins":origins,"AllowedMethods":["PUT","GET","HEAD"],
        "AllowedHeaders":["Content-Type","Range"],"ExposeHeaders":["ETag","Content-Length","Content-Range"],"MaxAgeSeconds":600}]})

def check_connection():
    """Verify the bucket with a small file of its own, without touching operational attachment objects."""
    _verified_put("workspace/system/health",b"kurtex-storage-v1","text/plain")

def expire_staging(s3=None):
    """Staging objects are never case-visible; abandoned uploads go after a day."""
    from datetime import datetime,timezone,timedelta
    s3=s3 or client()
    cutoff=datetime.now(timezone.utc)-timedelta(days=1)
    removed=0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket(),Prefix="workspace/staging/"):
        for item in page.get("Contents",[]):
            if item["LastModified"]<cutoff:
                s3.delete_object(Bucket=bucket(),Key=item["Key"])
                removed+=1
    return removed

def run_maintenance(root):
    """Run from the bot's existing singleton parent, not from request workers."""
    if not enabled():return
    import time
    import sqlite3
    root=Path(root)
    root.mkdir(parents=True,exist_ok=True)
    if direct_enabled():
        try:
            configure_cors(os.environ.get("KURTEX_S3_CORS_ORIGINS",""))
            log.info("Attachment bucket browser CORS configured")
        except Exception:
            log.warning("Bucket CORS setup failed; clients will use local upload fallback",exc_info=True)
    while True:
        try:
            s3=client()
            check_connection()
            log.info("Attachment bucket connection verified")
            if os.getenv("KURTEX_S3_BACKFILL","0")=="1":
                with sqlite3.connect(root.parent/"attachment_bucket_migration.sqlite3",timeout=10) as db:
                    db.execute("CREATE TABLE IF NOT EXISTS verified (object_key TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, sha256 TEXT NOT NULL)")
                    copied=skipped=failed=0
                    for folder in root.iterdir():
                        if not folder.is_dir() or folder.is_symlink():continue
                        for path in folder.iterdir():
                            if not path.is_file() or path.is_symlink():continue
                            try:
                                k=key(folder.name,path.name)
                                stat=path.stat()
                                record=db.execute("SELECT size,mtime_ns,sha256 FROM verified WHERE object_key=?",(k,)).fetchone()
                                if record and record[:2]==(stat.st_size,stat.st_mtime_ns):
                                    skipped+=1
                                    continue
                                mirror(folder.name,path,verify_download=True)
                                if path.stat().st_mtime_ns!=stat.st_mtime_ns:continue
                                sha=digest(path.read_bytes())
                                db.execute("INSERT OR REPLACE INTO verified VALUES (?,?,?,?)",(k,stat.st_size,stat.st_mtime_ns,sha))
                                db.commit()
                                copied+=1
                                time.sleep(.15)
                            except (ValueError,FileNotFoundError):
                                continue
                            except Exception:
                                failed+=1
                                log.warning("Attachment migration item failed",exc_info=True)
                                time.sleep(1)
                    log.info("Attachment migration: copied=%s already_verified=%s failed=%s",copied,skipped,failed)
            expire_staging(s3)
        except Exception:
            log.warning("Attachment bucket maintenance failed; local storage remains available",exc_info=True)
        time.sleep(900)

if __name__=="__main__":
    import argparse
    import json
    parser=argparse.ArgumentParser(description="Copy and verify attachments; originals are retained")
    parser.add_argument("--root",default="/app/data/workspace_uploads")
    parser.add_argument("--apply",action="store_true",help="Actually copy; default is dry run")
    args=parser.parse_args()
    if args.apply and not enabled():parser.error("Enable S3 before applying migration")
    result=migrate(args.root,dry_run=not args.apply)
    print(json.dumps(result))
    raise SystemExit(1 if result["failed"] else 0)

