"""Parts Engine 3 provider adapters. Optional billable services require explicit opt-in."""
from __future__ import annotations
import json
from ipaddress import ip_address
import logging
import os
import re
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)
_LOCK = Lock()
_CIRCUIT = {}
_TRUE = {"1", "true", "yes", "on"}


def enabled(key):
    return os.getenv(key, "").strip().lower() in _TRUE


def cloudflare_configured():
    return bool(enabled("PARTS_CF_SEARCH") and os.getenv("CLOUDFLARE_ACCOUNT_ID") and
                os.getenv("CLOUDFLARE_API_TOKEN"))


def browser_configured():
    return bool(enabled("PARTS_CF_BROWSER") and os.getenv("CLOUDFLARE_ACCOUNT_ID") and
                os.getenv("CLOUDFLARE_API_TOKEN"))


def public_https(url):
    try:
        p = urlsplit(url)
        if not (len(url) <= 2048 and p.scheme == "https" and p.hostname and not p.username and not p.password and p.port in (None,443)):
            return False
        host=p.hostname.rstrip(".").lower()
        try:
            return ip_address(host).is_global
        except ValueError:
            return "." in host and not host.endswith((".localhost",".local",".internal",".home.arpa")) and not re.fullmatch(r"[0-9.]+",host)
    except (TypeError, ValueError):
        return False


def _request(path, payload, service, timeout=8, cap=2_000_000):
    # Never expose tokens or provider response bodies in logs.
    account = os.getenv("CLOUDFLARE_ACCOUNT_ID","").strip()
    token = os.getenv("CLOUDFLARE_API_TOKEN","").strip()
    if not re.fullmatch(r"[a-fA-F0-9]{32}", account) or not token:
        return None, "not_configured"
    with _LOCK:
        if _CIRCUIT.get(service,0) > time.monotonic():
            return None, "cooldown"
    try:
        request = Request("https://api.cloudflare.com/client/v4/accounts/"+account+path,
                          data=json.dumps(payload).encode(), headers={"Authorization":"Bearer "+token,
                          "Content-Type":"application/json","Accept":"application/json"}, method="POST")
        with urlopen(request,timeout=timeout) as response:
            raw=response.read(cap+1)
        if len(raw)>cap:
            return None,"oversize"
        data=json.loads(raw)
        if not isinstance(data,dict) or data.get("success") is False or data.get("ok") is False or data.get("error"):
            return None,"provider_error"
        return data,"ok"
    except HTTPError as exc:
        status=exc.code
        reason={400:"bad_request",401:"credentials",402:"quota",403:"permissions",429:"rate_limit"}.get(status,"unavailable")
        if status in (400,401,402,403,429):
            with _LOCK:
                _CIRCUIT[service]=time.monotonic()+60
        log.warning("Parts v3 provider=%s status=%s",service,reason)
        return None,reason
    except (OSError, ValueError, TypeError):
        log.warning("Parts v3 provider=%s unavailable",service)
        return None,"unavailable"


def reserve_search_request():
    """Persistent daily UTC allowance; reserve before sending, including failed calls."""
    from datetime import datetime, timezone
    from backend.storage.db import write_tx
    try:
        limit = max(0, min(10000, int(os.getenv("PARTS_CF_DAILY_LIMIT", "100"))))
        day = datetime.now(timezone.utc).date().isoformat()
        with write_tx() as db:
            db.execute("CREATE TABLE IF NOT EXISTS parts_provider_usage (day TEXT PRIMARY KEY, requests INTEGER NOT NULL)")
            db.execute("INSERT OR IGNORE INTO parts_provider_usage(day,requests) VALUES(?,0)",(day,))
            changed = db.execute("UPDATE parts_provider_usage SET requests=requests+1 WHERE day=? AND requests<?",(day,limit)).rowcount
        return changed == 1
    except Exception:
        log.warning("Parts v3 usage guard unavailable; paid search skipped")
        return False


def cloudflare_web(query):
    if not cloudflare_configured():
        return [],"not_configured"
    provider=os.getenv("PARTS_CF_SEARCH_PROVIDER","ceramic").strip()
    if provider not in ("ceramic","exa","linkup"):
        return [],"bad_config"
    payload={"query":str(query)[:1024],"provider":provider,"limit":10,
             "options":{"gateway":{"id":os.getenv("PARTS_CF_GATEWAY","default").strip() or "default"}}}
    alias=os.getenv("PARTS_CF_BYOK_ALIAS","").strip()
    if alias:
        payload["byokAlias"]=alias
    from backend.storage import parts_intelligence_store as intelligence
    cache_key={k:v for k,v in payload.items() if k!="byokAlias"}
    data=intelligence.cache_get("cloudflare-web-v1",cache_key)
    if data is None:
        if not reserve_search_request():
            return [],"daily_limit"
        started=time.monotonic()
        data,status=_request("/ai/websearch/",payload,"cloudflare_web")
        intelligence.event("cloudflare_web",status,int((time.monotonic()-started)*1000))
    else:
        status="ok"
    if not data:
        return [],status
    data=data.get("result",data)
    if not isinstance(data,dict) or not isinstance(data.get("items"),list):
        return [],"invalid_response"
    rows=[]
    for item in data["items"][:10]:
        if not isinstance(item,dict):
            continue
        url=str(item.get("url") or "")
        if not public_https(url):
            continue
        image=str(item.get("imageUrl") or "")
        rows.append({"title":str(item.get("title") or "")[:180],"url":url,
                     "snippet":str(item.get("description") or "")[:900],
                     "source":urlsplit(url).hostname,"image_url":image if public_https(image) else "",
                     "provider":"cloudflare_"+provider,"attributes":{}})
    if rows:
        intelligence.cache_put("cloudflare-web-v1",cache_key,data)
    log.info("Parts v3 Cloudflare provider=%s results=%d",provider,len(rows))
    return rows,"ok"


def browser_content(url):
    """Only explicit approved domains, never a general-purpose browser proxy."""
    if not browser_configured() or not public_https(url):
        return None
    from backend.ai.parts_visual_search import _public_address
    host=urlsplit(url).hostname.lower()
    domains=[x.strip().lower() for x in os.getenv("PARTS_CF_BROWSER_DOMAINS","").split(",") if x.strip()]
    if not any(host==d or host.endswith("."+d) for d in domains):
        return None
    try:
        _public_address(host,443)
    except (OSError,ValueError):
        return None
    data,status=_request("/browser-run/content",{"url":url},"cloudflare_browser",timeout=12,cap=2_000_000)
    html=data.get("result") if data else None
    return html if isinstance(html,str) and len(html)<=2_000_000 else None
