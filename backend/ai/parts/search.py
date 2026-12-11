"""Search query construction and result ranking."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import re
import time
from urllib.parse import urlparse
from .identity import (TRUSTED_DOMAINS, CATEGORY_HINTS, BAD_WORDS, BAD_VEHICLE_IMAGE_TERMS, normalize_part_number, _text_matches_part_number, _extract_tokens, _is_usable_image_url, photo_matches_product, _is_distributor_url, _photo_code_match, exact_identity_evidence, _is_marketplace_url, _is_marketplace_source, _is_mismatched_accessory, _format_shop_name, _host_from_url)
from .pricing import _parse_usd_price, _fmt_usd
logger=logging.getLogger(__name__)
_IMAGE_CACHE: dict[str, tuple[float,list[dict]]]={}

def search_part_images(
    part_number: str = "",
    name: str = "",
    manufacturer: str = "",
    category: str = "",
    limit: int = 8,
) -> tuple[list[dict], str]:
    """Multi-query Serper Google Images lookup tuned for high-precision heavy-duty part product photos."""
    from backend.ai.parts_ai_lookup import _serper_post, search_provider_configured
    api_key = os.getenv("SERPER_API_KEY", "").strip()
    if not api_key and not search_provider_configured():
        return [], "serper_not_configured"

    pn = re.sub(r"[^A-Za-z0-9._\-/ ]+", "", (part_number or "")).strip()[:80]
    nm = re.sub(r"[^A-Za-z0-9 /+&()._-]+", " ", (name or "")).strip()[:100]
    mfg = re.sub(r"[^A-Za-z0-9 ._-]+", " ", (manufacturer or "")).strip()[:60]
    cat = (category or "").strip().lower()
    if not pn and not nm:
        return [], "missing_query"

    cache_key = f"pm-img-v4-strict|{pn}|{nm}|{mfg}|{cat}|{limit}".lower()
    cached = _IMAGE_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < 7 * 86400:
        return cached[1], "serper_cache"

    ctx = CATEGORY_HINTS.get(cat, "heavy duty replacement part")
    queries: list[str] = []
    if pn:
        # Require the requested identifier even for contextual searches.
        queries.append(f'"{pn}" {mfg} {nm} heavy duty truck part'.strip())
        if mfg or nm:
            queries.append(f'"{pn}" {mfg} {nm}'.strip())
    else:
        queries.append(f"{mfg} {nm} replacement part".strip())
        queries.append(f"{mfg} {nm} {ctx}".strip())

    # Deduplicate queries while preserving order
    unique_queries = list(dict.fromkeys(q for q in queries if q))

    with ThreadPoolExecutor(max_workers=len(unique_queries)) as pool:
        responses = list(pool.map(
            lambda q: _serper_post("images", {"q": q, "gl": "us", "hl": "en", "num": 16}, api_key, timeout=6.5),
            unique_queries,
        ))

    pn_norm = normalize_part_number(pn)
    pn_digits = re.sub(r"[^0-9]", "", pn_norm)
    comp_tokens = _extract_tokens(f"{nm} {mfg}")
    candidates: dict[str, dict] = {}

    for q_idx, data in enumerate(responses):
        for rank, item in enumerate(data.get("images") or []):
            img_url = str(item.get("imageUrl") or "").strip()
            thumb_url = str(item.get("thumbnailUrl") or img_url).strip()
            src_url = str(item.get("link") or "").strip()
            title = str(item.get("title") or "").strip()
            source = str(item.get("source") or "").strip()

            if not _is_usable_image_url(img_url):
                if _is_usable_image_url(thumb_url):
                    img_url = thumb_url
                else:
                    continue
            if not src_url.startswith(("http://", "https://")):
                src_url = img_url

            width = int(item.get("imageWidth") or 0)
            height = int(item.get("imageHeight") or 0)
            if (width and width < 160) or (height and height < 130):
                continue
            # Reject wide website hero banners or tall sidebar strips (real part photos are near-square)
            if width and height:
                ratio = max(width, height) / max(1, min(width, height))
                if ratio > 2.6:
                    continue

            hay = f"{title} {source} {src_url} {img_url}".lower()
            if any(b in hay for b in BAD_WORDS):
                continue
            if any(w in title.lower() for w in ("logo", "banner", "icon", "placeholder")):
                continue

            host = (urlparse(src_url).hostname or "").lower()
            trusted = any(dom in host or dom in source.lower() for dom in TRUSTED_DOMAINS)
            is_parts_site = trusted or any(k in host for k in ("part", "truck", "diesel", "fleet", "tractor", "auto", "meritor", "bendix", "cummins", "paccar"))
            pn_matched = bool(pn_norm and len(pn_norm) >= 4 and _text_matches_part_number(pn, f"{title} {src_url} {img_url}"))
            pn_partial = bool(
                not pn_matched
                and len(pn_digits) >= 5
                and pn_digits in re.sub(r"[^0-9]", "", f"{title} {src_url}")
            )
            comp_hits = len(comp_tokens & _extract_tokens(f"{title} {src_url}")) if comp_tokens else 0

            # Always reject whole-vehicle / editorial stock photos unless the exact part number is matched
            if not pn_matched and any(bv in hay for bv in BAD_VEHICLE_IMAGE_TERMS):
                continue

            if not photo_matches_product({"image_url": img_url, "source_url": src_url, "title": title, "source": source}, pn, nm, mfg):
                continue

            score = max(0, 16 - rank) + (10 if q_idx == 0 else (5 if q_idx == 1 else 0))
            if pn_matched:
                score += 100
            elif pn_partial:
                score += 50
            if comp_hits:
                score += comp_hits * 20
            if trusted:
                score += 24
            elif is_parts_site:
                score += 12
            if _is_distributor_url(src_url):
                score += 14
            if width >= 360 and height >= 280:
                score += 8

            entry = {
                "image_url": img_url,
                "thumbnail_url": thumb_url if _is_usable_image_url(thumb_url) else img_url,
                "source_url": src_url,
                "title": title[:160],
                "source": (source or host)[:80],
                "_score": score,
            }
            if img_url not in candidates or score > candidates[img_url]["_score"]:
                candidates[img_url] = entry

    ranked = sorted(candidates.values(), key=lambda x: -x["_score"])[:max(1, min(limit, 10))]
    results = [{k: v for k, v in item.items() if k != "_score"} for item in ranked]
    if results:
        _IMAGE_CACHE[cache_key] = (time.time(), results)
    if responses and all(d.get("_provider_error") for d in responses):
        return [], "provider_" + str(responses[0]["_provider_error"])
    return results, "serper"


def search_part_web(
    part_number: str = "",
    name: str = "",
    manufacturer: str = "",
    notes: str = "",
) -> tuple[list[dict], str]:
    """Multi-query Serper organic Google Search for part specs, OEM cross-references, and diagnostics."""
    from backend.ai.parts_ai_lookup import _serper_post, search_provider_configured
    from backend.ai import parts_providers, parts_engine_v3
    rows=[]
    if parts_engine_v3.enabled() and parts_providers.cloudflare_configured():
        query = (str(part_number or "") + " " + str(manufacturer or "") + " truck part product catalog").strip() if part_number else (str(name or "") + " " + str(manufacturer or "") + " truck part").strip()
        rows, status = parts_providers.cloudflare_web(query)
        from backend.ai.parts.discovery import sufficient_discovery
        if sufficient_discovery(part_number,name,rows):
            return rows, "cloudflare_web"
        logger.info("Parts v3 Cloudflare search fallback: %s", status)
    api_key = os.getenv("SERPER_API_KEY", "").strip()
    if not api_key and not search_provider_configured():
        # Do not discard useful Cloudflare discoveries merely because fallback is unavailable.
        if rows:
            from backend.ai.parts.discovery import merge_results
            return merge_results(part_number,name,rows), "cloudflare_web_partial"
        return [], "serper_not_configured"

    pn = re.sub(r"[^A-Za-z0-9._\-/ ]+", "", (part_number or "")).strip()[:80]
    nm = re.sub(r"[^A-Za-z0-9 /+&()._-]+", " ", (name or "")).strip()[:100]
    mfg = re.sub(r"[^A-Za-z0-9 ._-]+", " ", (manufacturer or "")).strip()[:60]
    hint = re.sub(r"[^A-Za-z0-9 /+&()._-]+", " ", (notes or "")).strip()[:80]

    queries: list[str] = []
    if pn:
        queries.append(f'"{pn}"')
        queries.append(f'"{pn}" {mfg} {nm} specs cross reference truck part'.strip())
        queries.append(f'{pn} {mfg} {nm} heavy duty replacement compatibility troubleshooting'.strip())
        queries.append(f'"{pn}" price -site:ebay.com -site:amazon.com -site:walmart.com')
    else:
        queries.append(f'{mfg} {nm} {hint} heavy duty truck part specs OEM'.strip())
        queries.append(f'{mfg} {nm} semi truck failure symptoms diagnostic checks'.strip())

    unique_queries = list(dict.fromkeys(q for q in queries if q))
    # v3 starts with the smallest exact-number query; only broaden when empty.
    if parts_engine_v3.enabled() and pn:
        unique_queries = unique_queries[:2]
    with ThreadPoolExecutor(max_workers=len(unique_queries)) as pool:
        responses = list(pool.map(
            lambda q: _serper_post("search", {"q": q, "gl": "us", "hl": "en", "num": 8}, api_key, timeout=6.5),
            unique_queries,
        ))

    seen_urls: set[str] = set()
    results: list[dict] = []
    for data in responses:
        kg = data.get("knowledgeGraph") or {}
        if kg.get("description"):
            results.append({
                "title": str(kg.get("title") or "")[:160],
                "url": str(kg.get("descriptionLink") or ""),
                "snippet": str(kg.get("description") or "")[:800],
                "source": "Knowledge Graph",
                "attributes": kg.get("attributes") or {},
            })
        for item in data.get("organic") or []:
            url = str(item.get("link") or "").strip()
            if not url.startswith(("http://", "https://")) or url in seen_urls:
                continue
            seen_urls.add(url)
            host = (urlparse(url).hostname or "").lower().removeprefix("www.")
            trusted = any(dom in host for dom in TRUSTED_DOMAINS)
            results.append({
                "title": str(item.get("title") or "")[:180],
                "url": url,
                "snippet": str(item.get("snippet") or "")[:900],
                "source": host[:80],
                "attributes": item.get("attributes") or {},
                "price": item.get("price"),
                "priceRange": item.get("priceRange"),
                "_trusted": trusted,
            })

    results.sort(key=lambda r: (not (_photo_code_match(pn,r.get("title","")) or _photo_code_match(pn,urlparse(r.get("url") or "").path)), 0 if _is_distributor_url(r.get("url") or "") else (1 if r.get("_trusted") else 2)))
    clean_res = [{k: v for k, v in r.items() if k != "_trusted"} for r in results[:16]]
    if rows or parts_engine_v3.enabled():
        from backend.ai.parts.discovery import merge_results
        merged=merge_results(pn,nm,clean_res+rows)
        if merged:
            return merged,"cloudflare_serper_fallback" if clean_res and rows else "cloudflare_web" if rows else "serper"
    if responses and all(d.get("_provider_error") for d in responses):
        return [], "provider_" + str(responses[0]["_provider_error"])
    return clean_res, "serper"


def search_part_shopping(
    part_number: str = "",
    name: str = "",
    manufacturer: str = "",
    limit: int = 12,
) -> tuple[list[dict], str]:
    """Live Google Shopping lookup via Serper for real commercial distributor / shop prices."""
    from backend.ai.parts_ai_lookup import _serper_post, search_provider_configured
    api_key = os.getenv("SERPER_API_KEY", "").strip()
    if not api_key:
        return [], "serper_not_configured"

    pn = re.sub(r"[^A-Za-z0-9._\-/ ]+", "", (part_number or "")).strip()[:80]
    nm = re.sub(r"[^A-Za-z0-9 /+&()._-]+", " ", (name or "")).strip()[:100]
    mfg = re.sub(r"[^A-Za-z0-9 ._-]+", " ", (manufacturer or "")).strip()[:60]
    if not pn and not nm:
        return [], "missing_query"

    queries: list[str] = []
    if pn:
        queries.append(f'"{pn}"')
        queries.append(f"{pn} {mfg}".strip())
    else:
        queries.append(f"{mfg} {nm} truck part".strip())

    unique_queries = list(dict.fromkeys(q for q in queries if q))
    with ThreadPoolExecutor(max_workers=len(unique_queries)) as pool:
        responses = list(pool.map(
            lambda q: _serper_post("shopping", {"q": q, "gl": "us", "hl": "en", "num": 15}, api_key, timeout=6.5),
            unique_queries,
        ))

    query_ctx = f"{pn} {mfg} {nm}".strip()
    out: list[dict] = []
    seen_keys: set[tuple[str, float]] = set()
    for data in responses:
        for item in data.get("shopping") or []:
            title = str(item.get("title") or "").strip()
            source = str(item.get("source") or "").strip()
            link = str(item.get("link") or "").strip()
            raw_price = item.get("price")

            if _is_marketplace_url(link) or _is_marketplace_source(source):
                continue
            price_num = _parse_usd_price(raw_price)
            if price_num is None:
                continue
            if pn and not _text_matches_part_number(pn, f"{title} {link}"):
                continue
            if _is_mismatched_accessory(query_ctx, title):
                continue

            shop = _format_shop_name(link, source)
            host = _host_from_url(link)
            key = ((host or shop.lower()), round(price_num, 2))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            img_u = str(item.get("imageUrl") or "").strip()
            out.append({
                "shop": shop,
                "price": _fmt_usd(price_num),
                "price_num": round(price_num, 2),
                "url": link if link.startswith(("http://", "https://")) else "",
                "source": (host or source)[:80],
                "title": title[:180],
                "image_url": img_u if _is_usable_image_url(img_u) else "",
                "origin": "distributor",
                "_is_dist": _is_distributor_url(link),
            })
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break

    out.sort(key=lambda x: (0 if x.get("_is_dist") else 1, x["price_num"]))
    clean = [{k: v for k, v in item.items() if k != "_is_dist"} for item in out]
    return clean, "serper_shopping"
