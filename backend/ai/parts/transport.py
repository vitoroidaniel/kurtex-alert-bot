"""Provider transport, caching and error normalization."""
from __future__ import annotations
import json
import logging
import os
import time
import urllib.request
logger=logging.getLogger(__name__)

def search_provider_configured():
    from backend.ai import parts_providers
    return bool(os.getenv("SERPER_API_KEY", "").strip() or os.getenv("SERPAPI_API_KEY", "").strip() or parts_providers.extra_configured() or parts_providers.cloudflare_configured())


def _search_error_kind(status, body=""):
    """Classify provider failures without logging credentials or response bodies."""
    text = body.lower()
    if any(x in text for x in ("credit", "quota", "balance", "subscription", "payment")) or status == 402:
        return "quota"
    if status in (401, 403) or any(x in text for x in ("invalid api key", "unauthorized", "authentication")):
        return "credentials"
    if status == 429:
        return "rate_limit"
    if status == 400:
        return "bad_request"
    return "unavailable"


def _secondary_search(endpoint, payload, timeout):
    """Optional independently configured Google search provider; same normalized schema."""
    from urllib.parse import urlencode
    key = os.getenv("SERPAPI_API_KEY", "").strip()
    if not key or endpoint not in ("search", "images"):
        return None
    params = {"engine": "google_images" if endpoint == "images" else "google",
              "q": payload["q"], "gl": payload.get("gl", "us"),
              "hl": payload.get("hl", "en"), "api_key": key}
    try:
        req = urllib.request.Request("https://serpapi.com/search.json?" + urlencode(params),
                                     headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(2_000_001))
        if not isinstance(data, dict) or data.get("error"):
            logger.warning("Secondary search %s returned provider error", endpoint)
            return None
        if endpoint == "search":
            return {"organic": data.get("organic_results") or []}
        rows = data.get("images_results") or data.get("image_results") or []
        return {"images": [{"title": p.get("title", ""), "source": p.get("source", ""),
                            "link": p.get("link", ""), "imageUrl": p.get("original", ""),
                            "thumbnailUrl": p.get("thumbnail", ""),
                            "imageWidth": p.get("original_width", 0),
                            "imageHeight": p.get("original_height", 0)}
                           for p in rows if isinstance(p, dict)]}
    except Exception as exc:
        # Never log exception text: the URL contains the secondary API key.
        logger.warning("Secondary search %s failed: %s status=%s", endpoint, type(exc).__name__, getattr(exc, "code", "unknown"))
        return None


def _serper_post(endpoint: str, payload: dict, api_key: str, timeout: float = 6.5) -> dict:
    from backend.ai import parts_engine_v3
    if not parts_engine_v3.enabled():
        return _serper_post_uncached(endpoint,payload,api_key,timeout)
    from backend.storage import parts_intelligence_store as intelligence
    cache_key={"endpoint":endpoint,"query":payload}
    cached=intelligence.cache_get("serper-v1",cache_key)
    if isinstance(cached,dict):
        return cached
    started=time.monotonic()
    result=_serper_post_uncached(endpoint,payload,api_key,timeout)
    if not result.get("_provider_error"):
        intelligence.cache_put("serper-v1",cache_key,result,21600 if any(result.get(k) for k in ("organic","images","shopping")) else 600)
    intelligence.event("serper_"+endpoint,result.get("_provider_error","ok"),int((time.monotonic()-started)*1000),len(result.get("organic") or result.get("images") or result.get("shopping") or []))
    return result


def _serper_post_uncached(endpoint: str, payload: dict, api_key: str, timeout: float = 6.5) -> dict:
    from urllib.error import HTTPError
    reason = "not_configured"
    if api_key:
        # Retry a rejected optional-parameter request using only the query.
        # Quota/auth failures cannot be repaired by repeating the request.
        for attempt in range(2):
            data_out = payload if attempt == 0 else {"q": payload["q"]}
            req = urllib.request.Request(
                f"https://google.serper.dev/{endpoint}",
                data=json.dumps(data_out).encode("utf-8"),
                headers={"X-API-KEY": api_key, "Content-Type": "application/json",
                         "User-Agent": "KurtexPartsManual/2.0"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and not (data.get("error") or data.get("message") or (data.get("statusCode") and data.get("statusCode") != 200)):
                    return data
                reason = _search_error_kind(data.get("statusCode") if isinstance(data, dict) else None,
                                            str(data.get("message") or data.get("error") or "") if isinstance(data, dict) else "")
                logger.warning("Serper %s provider error: %s", endpoint, reason)
            except HTTPError as exc:
                try:
                    body = exc.read(4096).decode("utf-8", errors="replace")
                except Exception:
                    body = ""
                reason = _search_error_kind(exc.code, body)
                logger.warning("Serper %s failed: HTTP %s reason=%s", endpoint, exc.code, reason)
            except Exception as exc:
                reason = "unavailable"
                logger.warning("Serper %s failed: %s", endpoint, type(exc).__name__)
            if reason != "bad_request" or attempt or set(payload) == {"q"}:
                break
    from backend.ai.parts_ai_lookup import _secondary_search
    fallback = _secondary_search(endpoint, payload, timeout)
    if fallback is not None:
        logger.info("Secondary search recovered %s lookup", endpoint)
        return fallback
    from backend.ai import parts_engine_v3, parts_providers
    if parts_engine_v3.enabled():
        alternative=parts_providers.extra_search(endpoint,payload)
        if alternative:
            return alternative
    return {"_provider_error": reason}
