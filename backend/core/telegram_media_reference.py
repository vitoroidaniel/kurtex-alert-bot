"""Interpret historical case media without changing the stored record.

An older media label is not a file type guarantee. Only a valid Telegram ID
may be handed to getFile; unfamiliar labels are served as downloads, never
inline. A failed provider retrieval remains an unresolved migration reference.
"""
import re
FILE_ID=re.compile(r"[A-Za-z0-9_-]{1,512}")
KIND=re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")

def parse(item):
    if isinstance(item,(list,tuple)) and len(item)>=2:
        kind,fid=item[:2]
    elif isinstance(item,dict):
        kind=item.get("type") or item.get("kind")
        fid=item.get("file_id") or item.get("id")
    else:raise ValueError("unsupported_entry_shape")
    if not isinstance(fid,str) or not FILE_ID.fullmatch(fid):raise ValueError("invalid_file_id")
    if not isinstance(kind,str) or not KIND.fullmatch(kind):raise ValueError("unsupported_kind")
    normalized=kind.lower()
    return (normalized if normalized in ("photo","video","document") else "attachment"),fid
