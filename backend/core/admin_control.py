"""Read-only control-plane admission check; disabled unless explicitly configured."""
import os
from urllib.parse import urlsplit
import requests

def reporting_allowed():
    origin=os.getenv("ADMIN_CONTROL_URL","").rstrip("/")
    token=os.getenv("ADMIN_CONTROL_TOKEN","")
    if not origin and not token:return True
    try:
        p=urlsplit(origin)
        if len(token)<32 or not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ("","/") or not (p.scheme=="https" or (p.scheme=="http" and p.hostname.endswith(".railway.internal"))):return False
        r=requests.get(origin+"/internal/maintenance/telegram",headers={"Authorization":"Bearer "+token,"Accept":"application/json"},timeout=(1,2),allow_redirects=False)
        if r.status_code!=200:return False
        data=r.json()
        return isinstance(data,dict) and data.get("active") is False and data.get("write_block") is False
    except (requests.RequestException,ValueError,TypeError):return False
