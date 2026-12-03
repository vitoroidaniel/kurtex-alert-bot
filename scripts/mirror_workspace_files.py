"""Explicit, non-destructive rehearsal copy of an offline workspace_uploads backup.
No metadata is modified and no local files are deleted. Output is a private manifest.
"""
import argparse
import json
import os
from pathlib import Path
from backend.storage.object_rehearsal import copy_file

def mirror(root, manifest):
    root=Path(root).resolve(strict=True)
    manifest=Path(manifest).resolve()
    if not root.is_dir() or root in manifest.parents:
        raise ValueError("Use a backup directory and a manifest outside it")
    counts={"files":0,"bytes":0}
    fd=os.open(manifest,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as out:
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                raise ValueError("Symlink in backup")
            if not path.is_file():
                continue
            rel=path.relative_to(root).as_posix()
            row=copy_file(path,rel)
            out.write(json.dumps({"relative_path":rel,**row},ensure_ascii=False)+"\n")
            out.flush()
            counts["files"]+=1
            counts["bytes"]+=row["size"]
    return counts

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("backup_directory")
    p.add_argument("manifest")
    a=p.parse_args()
    try:
        print(json.dumps(mirror(a.backup_directory,a.manifest)))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        raise SystemExit(1) from None
