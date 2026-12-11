"""Bounded inventory comparison. Differences are candidates, never deletion instructions."""
import re
from pathlib import Path
from backend.storage import attachment_bucket

ORIGINAL=re.compile(r"workspace/v1/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.[A-Za-z0-9]+$")
LIMIT=10000

def attachment_inventory(data_dir,limit=LIMIT):
    root=Path(data_dir)/"workspace_uploads"
    local=set();remote=set();local_bytes=remote_bytes=0
    truncated=False
    if root.is_dir():
        for folder in root.iterdir():
            if not folder.is_dir() or folder.is_symlink():continue
            for path in folder.iterdir():
                if not path.is_file() or path.is_symlink():continue
                try:
                    name=attachment_bucket.key(folder.name,path.name)
                    size=path.stat().st_size
                except (OSError,ValueError):continue
                if len(local)>=limit:truncated=True;break
                local.add(name);local_bytes+=size
            if truncated:break
    result={"local_originals":len(local),"local_bytes":local_bytes,"remote_originals":None,"remote_bytes":None,"local_only":None,"bucket_only":None,"complete":False,"state":"not_configured"}
    if not attachment_bucket.enabled():return result
    # Listing only; no GET content, no PUT, no deletion. Bound pages as well as keys.
    try:
        s3=attachment_bucket.client()
        paginator=s3.get_paginator("list_objects_v2")
        pages=0
        for page in paginator.paginate(Bucket=attachment_bucket.bucket(),Prefix="workspace/v1/",PaginationConfig={"PageSize":1000}):
            pages+=1
            for obj in page.get("Contents",[]):
                name=obj.get("Key","")
                if not ORIGINAL.fullmatch(name):continue
                if len(remote)>=limit:truncated=True;break
                remote.add(name);remote_bytes+=int(obj["Size"])
            if truncated or pages>=20 and page.get("IsTruncated",False):
                truncated=True;break
        result.update(remote_originals=len(remote),remote_bytes=remote_bytes,state="partial" if truncated else "available",complete=not truncated)
        if not truncated:result.update(local_only=len(local-remote),bucket_only=len(remote-local))
    except Exception:
        result["state"]="unavailable"
    return result
