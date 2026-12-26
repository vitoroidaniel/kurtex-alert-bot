"""Inventory originals on an independently restored, read-only volume copy."""
import argparse
import hashlib
import json
from pathlib import Path
from backend.infrastructure.native_providers import DIGEST
from backend.storage.migration_inventory import checksum
from backend.infrastructure.media_layout import KINDS,directory as media_directory

def inventory(root,snapshot_sha):
    if not DIGEST.fullmatch(snapshot_sha):raise ValueError("Pinned snapshot digest required")
    if root.is_symlink() or not root.is_dir():raise ValueError("Invalid restored volume root")
    files=[]
    for folder,kind in KINDS.items():
        directory=media_directory(root,folder)
        if not kind.required and not directory.is_symlink() and not directory.exists():continue
        if directory.is_symlink() or not directory.is_dir():raise ValueError("Missing restored original directory: "+folder)
        for path in sorted(directory.iterdir()):
            if path.is_symlink() or not path.is_file() or not kind.pattern.fullmatch(path.name):
                raise ValueError("Unexpected media file; reconcile before proceeding: "+folder)
            before=path.stat()
            sha=checksum(path)
            after=path.stat()
            if (before.st_size,before.st_mtime_ns,before.st_ino)!=(after.st_size,after.st_mtime_ns,after.st_ino):raise RuntimeError("Restored source changed during inventory")
            if folder=="ai-media" and path.name!=sha:raise ValueError("AI original digest mismatch")
            files.append({"path":folder+"/"+path.name,"size":before.st_size,"sha256":sha})
    return {"format":1,"snapshot_manifest_sha256":snapshot_sha,"files":files}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--copy",type=Path,required=True)
    p.add_argument("--snapshot-sha",required=True)
    p.add_argument("--output",type=Path,required=True)
    a=p.parse_args()
    if a.output.resolve().is_relative_to(a.copy.resolve()):raise ValueError("Write receipt outside restored source")
    if not a.copy.resolve().is_dir():raise ValueError("Restored copy required")
    import os
    if not (os.statvfs(a.copy).f_flag & os.ST_RDONLY):raise RuntimeError("Source must be mounted read-only")
    report=inventory(a.copy,a.snapshot_sha)
    raw=(json.dumps(report,sort_keys=True,separators=(",",":"))+"\n").encode()
    with a.output.open("xb") as f:f.write(raw)
    print(json.dumps({"files":len(report["files"]),"bytes":sum(x["size"] for x in report["files"]),"manifest_sha256":hashlib.sha256(raw).hexdigest()}))

if __name__=="__main__":main()
