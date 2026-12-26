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
                (os.getenv("PARTS_CF_BROWSER_TOKEN") or os.getenv("CLOUDFLARE_API_TOKEN")))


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
    token = (os.getenv("PARTS_CF_BROWSER_TOKEN","").strip() if service=="cloudflare_browser" else "") or os.getenv("CLOUDFLARE_API_TOKEN","").strip()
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


USAGE_SCHEMA = "CREATE TABLE IF NOT EXISTS parts_provider_usage (day TEXT PRIMARY KEY, requests INTEGER NOT NULL)"


def reserve_search_request():
    """Persistent daily UTC allowance; reserve before sending, including failed calls."""
    from datetime import datetime, timezone
    from backend.storage.db import write_tx
    try:
        limit = max(0, min(10000, int(os.getenv("PARTS_CF_DAILY_LIMIT", "100"))))
        day = datetime.now(timezone.utc).date().isoformat()
        with write_tx() as db:
            db.execute(USAGE_SCHEMA)
            db.execute("INSERT INTO parts_provider_usage(day,requests) VALUES(?,0) ON CONFLICT DO NOTHING",(day,))
            changed = db.execute("UPDATE parts_provider_usage SET requests=requests+1 WHERE day=? AND requests<?",(day,limit)).rowcount
        return changed == 1
    except Exception:
        log.warning("Parts v3 usage guard unavailable; paid search skipped")
        return None


def cloudflare_web(query,*,force=False):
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
    data=None if force else intelligence.cache_get("cloudflare-web-v1",cache_key)
    cache_hit=data is not None
    if data is None:
        with _LOCK:
            if _CIRCUIT.get("cloudflare_web",0)>time.monotonic():
                return [],"cooldown"
        reservation=reserve_search_request()
        if reservation is not True:
            return [],"daily_limit" if reservation is False else "budget_storage_error"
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
    if not cache_hit:
        intelligence.cache_put("cloudflare-web-v1",cache_key,data,21600 if rows else 600)
    log.info("Parts v3 Cloudflare provider=%s results=%d",provider,len(rows))
    return rows,"ok"


def browser_content(url):
    """Only explicit approved domains, never a general-purpose browser proxy."""
    if not browser_configured() or not public_https(url):
        return None
    from backend.ai.parts_visual_search import _public_address
    host=urlsplit(url).hostname.lower()
    domains=[x.strip().lower() for x in os.getenv("PARTS_CF_BROWSER_DOMAINS","").split(",") if x.strip()]
    from backend.storage.parts_supplier_registry import domain_for
    if not domain_for(url) or not any(host==d or host.endswith("."+d) for d in domains):
        return None
    try:
        _public_address(host,443)
    except (OSError,ValueError):
        return None
    from backend.storage import parts_intelligence_store as intelligence
    with _LOCK:
        if _CIRCUIT.get("cloudflare_browser",0)>time.monotonic():
            return None
    if not intelligence.reserve_optional("browser"):
        return None
    started=time.monotonic()
    domain=domain_for(url)
    # Limit all browser requests to the reviewed supplier's HTTPS origin family.
    # This intentionally sacrifices some third-party widgets for safe extraction.
    pattern=r"^https://(?:[a-zA-Z0-9-]+\.)*"+re.escape(domain)+r"(?::443)?(?:/|$)"
    payload={"url":url,"allowRequestPattern":[pattern],"rejectResourceTypes":["image","media","font"],"gotoOptions":{"waitUntil":"domcontentloaded","timeout":10000}}
    data,status=_request("/browser-rendering/content",payload,"cloudflare_browser",timeout=15,cap=2_000_000)
    intelligence.event("cloudflare_browser",status,int((time.monotonic()-started)*1000))
    html=data.get("result") if data else None
    return html if isinstance(html,str) and len(html)<=2_000_000 else None


def extra_configured():
    return bool((enabled("PARTS_BRAVE_SEARCH") and os.getenv("BRAVE_SEARCH_API_KEY")) or
                (enabled("PARTS_BRIGHTDATA_SEARCH") and os.getenv("BRIGHTDATA_API_KEY") and os.getenv("BRIGHTDATA_SERP_ZONE")))


def _extra_request(provider,request):
    from backend.storage import parts_intelligence_store as intelligence
    if not intelligence.reserve_optional(provider):
        return None
    started=time.monotonic()
    try:
        with urlopen(request,timeout=8) as response:
            raw=response.read(2_000_001)
        if len(raw)>2_000_000:
            raise ValueError("Oversize")
        data=json.loads(raw)
        if not isinstance(data,dict) or data.get("error"):
            raise ValueError("Provider response")
        intelligence.event(provider,"ok",int((time.monotonic()-started)*1000))
        return data
    except (OSError,ValueError,TypeError) as exc:
        intelligence.event(provider,"error",int((time.monotonic()-started)*1000))
        log.warning("Parts optional provider=%s error=%s status=%s",provider,type(exc).__name__,getattr(exc,"code","unknown"))
        return None


def extra_search(endpoint,payload):
    """Optional fallback adapters. Explicit flags, keys and independent caps."""
    from urllib.parse import urlencode
    q=str(payload.get("q") or "")[:180]
    if not q or endpoint not in ("search","images"):
        return None
    if endpoint=="search" and enabled("PARTS_BRIGHTDATA_SEARCH"):
        key=os.getenv("BRIGHTDATA_API_KEY","").strip()
        zone=os.getenv("BRIGHTDATA_SERP_ZONE","").strip()
        if key and zone:
            target="https://www.google.com/search?"+urlencode({"q":q,"gl":"us","hl":"en","brd_json":"1"})
            req=Request("https://api.brightdata.com/request",data=json.dumps({"zone":zone,"url":target,"format":"raw"}).encode(),
                        headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"},method="POST")
            data=_extra_request("brightdata",req)
            if data:
                rows=[{"title":str(r.get("title") or "")[:180],"link":r.get("link"),"snippet":str(r.get("description") or "")[:900]}
                      for r in (data.get("organic") or [])[:16] if isinstance(r,dict) and public_https(r.get("link",""))]
                if rows:
                    return {"organic":rows}
    if enabled("PARTS_BRAVE_SEARCH"):
        key=os.getenv("BRAVE_SEARCH_API_KEY","").strip()
        if key:
            path="images/search" if endpoint=="images" else "web/search"
            query=urlencode({"q":q,"count":20,"country":"US","search_lang":"en","spellcheck":"false","safesearch":"strict"})
            req=Request("https://api.search.brave.com/res/v1/"+path+"?"+query,headers={"X-Subscription-Token":key,"Accept":"application/json"})
            data=_extra_request("brave",req)
            if data and endpoint=="search":
                rows=[{"title":str(r.get("title") or "")[:180],"link":r.get("url"),"snippet":str(r.get("description") or "")[:900]}
                      for r in (data.get("web",{}).get("results") or [])[:16] if isinstance(r,dict) and public_https(r.get("url",""))]
                if rows:
                    return {"organic":rows}
            elif data:
                rows=[]
                for r in (data.get("results") or [])[:30]:
                    if not isinstance(r,dict):
                        continue
                    image=(r.get("properties") or {}).get("url","")
                    link=r.get("url","")
                    thumb=(r.get("thumbnail") or {}).get("src","")
                    if public_https(image) and public_https(link):
                        rows.append({"title":str(r.get("title") or "")[:160],"link":link,"imageUrl":image,"thumbnailUrl":thumb if public_https(thumb) else image})
                if rows:
                    return {"images":rows}
    return None
