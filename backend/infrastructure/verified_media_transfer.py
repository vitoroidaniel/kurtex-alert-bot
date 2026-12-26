"""Copy only pinned AI/support originals from a read-only restored volume.

Never overwrite or delete a destination. Existing objects must match exactly.
This is a separate operator tool, not production startup or release approval.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import mimetypes
from backend.infrastructure.historical_media_audit import load_manifest,local_bytes,AI_LIMIT,SUPPORT_LIMIT
from backend.infrastructure.native_providers import ObjectStore

def transfer(root,receipts,store,*,apply=False):
    totals={"verified_existing":0,"would_copy":0,"copied_verified":0,"conflicts":0,"source_invalid":0,"destination_errors":0}
    for path,receipt in sorted(receipts.items()):
        folder,name=path.split("/")
        limit=AI_LIMIT if folder=="ai-media" else SUPPORT_LIMIT
        key=("ai-media/v1/" if folder=="ai-media" else "support/v1/")+name
        try:
            raw=local_bytes(root,path,receipt,limit)
            sha=hashlib.sha256(raw).hexdigest()
            if folder=="ai-media" and name!=sha:raise ValueError("AI digest mismatch")
        except (OSError,ValueError,LookupError):
            totals["source_invalid"]+=1;continue
        try:existing=store.read(key,limit)
        except FileNotFoundError:existing=None
        except Exception:
            totals["destination_errors"]+=1;continue
        if existing is not None:
            totals["verified_existing" if existing==raw else "conflicts"]+=1
            continue
        if not apply:
            totals["would_copy"]+=1;continue
        try:
            # Conditional creation also protects against a concurrent uploader.
            store.client.put_object(Bucket=store.name,Key=key,Body=raw,
                ContentType=mimetypes.guess_type(name)[0] or "application/octet-stream",
                Metadata={"sha256":sha},IfNoneMatch="*")
            if store.read(key,limit)!=raw:raise IOError("Readback mismatch")
            totals["copied_verified"]+=1
        except Exception:
            totals["destination_errors"]+=1
    return {"counts":totals,"applied":apply,
            "passed":not any(totals[k] for k in ("conflicts","source_invalid","destination_errors","would_copy")),
            "scope":"pinned original AI/support files only; not full attachment acceptance",
            "external_attachments_verified":False}

def main():
    if os.getenv("KURTEX_RUNTIME")!="verified-media-transfer":raise RuntimeError("Dedicated operator role required")
    if any(os.getenv(k) for k in ("BOT_TOKEN","DATABASE_URL","KURTEX_DATABASE_URL","KURTEX_ARCHIVE_ADMIN_URL")):
        raise RuntimeError("No polling or database writer configuration allowed")
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--copy",type=Path,required=True)
    p.add_argument("--media-manifest",type=Path,required=True)
    p.add_argument("--media-manifest-sha",required=True)
    p.add_argument("--snapshot-sha",required=True)
    p.add_argument("--apply",action="store_true")
    a=p.parse_args()
    if not (os.statvfs(a.copy).f_flag & os.ST_RDONLY):raise RuntimeError("Original volume copy must be mounted read-only")
    receipts=load_manifest(a.media_manifest,a.media_manifest_sha,a.snapshot_sha)
    store=ObjectStore()
    try:
        result=transfer(a.copy,receipts,store,apply=a.apply)
        print("[VERIFIED MEDIA TRANSFER] "+json.dumps(result,sort_keys=True),flush=True)
        if not result["passed"]:raise SystemExit(1)
    finally:store.client.close()

if __name__=="__main__":main()
