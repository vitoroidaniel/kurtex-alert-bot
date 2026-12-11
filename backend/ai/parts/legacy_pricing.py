"""Compatibility-only commercial quote collection for the legacy engine."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import re
from urllib.parse import urlparse
from .identity import (_host_from_url,_format_shop_name,_is_marketplace_url,_is_marketplace_source,_is_non_shop_url,_is_commercial_shop_url,_is_category_or_search_url,_is_mismatched_accessory,_text_matches_part_number,_is_usable_image_url,normalize_part_number)
from .pricing import _fmt_usd,_parse_usd_price,_extract_prices_from_text

def collect_legacy_quotes(parsed_user_pages, shopping_results, web_results, photos, target_pn, part_ctx, pn, draft, nm, mfg):
    from backend.ai.parts_ai_lookup import parse_reference_url, search_part_shopping
    # Strictly deterministic commercial distributor / repair-shop price extraction
    # Priority: user links (structured) > Google Shopping commercial listings > verified distributor organic/JSON-LD
    # NEVER eBay/Amazon/marketplaces, NEVER raw HTML body text, NEVER unrelated accessories or wrong part numbers, NEVER LLM-guessed.
    user_quotes_by_key: dict[str, dict] = {}
    shop_quotes_by_key: dict[str, dict] = {}
    dist_quotes_by_key: dict[str, dict] = {}

    def _shop_key(url: str, shop_name: str) -> str:
        host = _host_from_url(url)
        if host and host not in ("google.com", "shopping.google.com"):
            return host
        return re.sub(r"[^a-z0-9]+", "", (shop_name or "").lower())

    def _record_quote(bucket: dict[str, dict], url: str, price_num: float | None, fallback_source: str, origin: str) -> None:
        if price_num is None or not isinstance(price_num, (int, float)):
            return
        val = round(float(price_num), 2)
        if not (1.0 <= val <= 25000.0):
            return
        shop = _format_shop_name(url, fallback_source)
        key = _shop_key(url, shop)
        if not key:
            return
        host = _host_from_url(url)
        entry = {
            "shop": shop,
            "price": _fmt_usd(val),
            "price_num": val,
            "url": url if url.startswith(("http://", "https://")) else "",
            "source": (host if host and host not in ("google.com", "shopping.google.com") else fallback_source)[:80],
            "origin": origin,
        }
        prev = bucket.get(key)
        if prev is None:
            bucket[key] = entry

    # 1. User-submitted non-marketplace reference links (structured JSON-LD / meta prices only)
    for page in parsed_user_pages:
        u = page.get("url") or ""
        if _is_marketplace_url(u) or not page.get("prices"):
            continue
        _record_quote(user_quotes_by_key, u, page["prices"][0], page.get("source") or "", "user")

    # 2. Live Google Shopping commercial listings (re-verified against full part_ctx & exact target_pn)
    for item in shopping_results:
        u = item.get("url") or ""
        src = item.get("source") or item.get("shop") or ""
        title = item.get("title") or ""
        if _is_marketplace_url(u) or _is_marketplace_source(src):
            continue
        if target_pn and not _text_matches_part_number(target_pn, f"{title} {u}"):
            continue
        if _is_mismatched_accessory(part_ctx, title):
            continue
        _record_quote(shop_quotes_by_key, u, item.get("price_num"), item.get("shop") or src, "distributor")

    # 3. Verified commercial shop organic search results (exact PN match, non-category, non-accessory, non-marketplace)
    dist_urls_to_probe: list[str] = []
    seen_probe_hosts: set[str] = set()
    for r in web_results:
        u = r.get("url") or ""
        title = r.get("title") or ""
        snippet = r.get("snippet") or ""
        if not u or _is_marketplace_url(u) or _is_non_shop_url(u) or not _is_commercial_shop_url(u) or _is_category_or_search_url(u):
            continue
        if _is_mismatched_accessory(part_ctx, title):
            continue
        title_url_matches_pn = (not target_pn) or _text_matches_part_number(target_pn, f"{title} {u}")
        any_matches_pn = title_url_matches_pn or _text_matches_part_number(target_pn, snippet)
        if not any_matches_pn:
            continue

        # Prefer structured price fields from Serper; only fall back to snippet regex when title/URL explicitly matches part_number
        structured_p: float | None = None
        for pk in ("price", "priceRange"):
            if r.get(pk) is not None:
                cand = _parse_usd_price(r[pk])
                if cand is not None:
                    structured_p = cand
                    break
        if structured_p is None:
            for k, v in (r.get("attributes") or {}).items():
                if "price" in str(k).lower():
                    cand = _parse_usd_price(v)
                    if cand is not None:
                        structured_p = cand
                        break

        chosen_p = structured_p
        if chosen_p is None and title_url_matches_pn:
            snip_prices = _extract_prices_from_text(snippet)
            if snip_prices:
                chosen_p = snip_prices[0]

        if chosen_p is not None:
            _record_quote(dist_quotes_by_key, u, chosen_p, r.get("source") or "", "distributor")
        elif title_url_matches_pn:
            h_probe = _host_from_url(u)
            if (
                h_probe
                and h_probe not in user_quotes_by_key
                and h_probe not in shop_quotes_by_key
                and h_probe not in dist_quotes_by_key
                and h_probe not in seen_probe_hosts
                and len(dist_urls_to_probe) < 3
            ):
                seen_probe_hosts.add(h_probe)
                dist_urls_to_probe.append(u)

    # 4. Scrape up to 4 top exact-PN product pages from web_results in parallel for real vendor JSON-LD/og:image product photos & verified distributor prices
    probed_dist_photos: list[dict] = []
    have_primary = len(set(user_quotes_by_key.keys()) | set(shop_quotes_by_key.keys()) | set(dist_quotes_by_key.keys()))
    scrape_urls: list[str] = list(dist_urls_to_probe)
    seen_scrape_hosts: set[str] = {_host_from_url(u) for u in scrape_urls if u}
    for r in web_results:
        if len(scrape_urls) >= 4:
            break
        u = r.get("url") or ""
        if not u or u in scrape_urls or _is_category_or_search_url(u) or u.lower().endswith(".pdf"):
            continue
        if any(skip in (urlparse(u).hostname or "").lower() for skip in ("youtube.", "facebook.", "instagram.", "reddit.", "scribd.")):
            continue
        title = r.get("title") or ""
        if target_pn and not _text_matches_part_number(target_pn, f"{title} {u}"):
            continue
        if _is_mismatched_accessory(part_ctx, title):
            continue
        h_s = _host_from_url(u)
        if h_s and h_s not in seen_scrape_hosts:
            seen_scrape_hosts.add(h_s)
            scrape_urls.append(u)

    if scrape_urls and (have_primary < 3 or len(photos) < 5):
        probe_list = scrape_urls[:4]
        with ThreadPoolExecutor(max_workers=len(probe_list)) as pool:
            for probed in pool.map(lambda link: parse_reference_url(link, timeout=3.5), probe_list):
                if not probed:
                    continue
                p_url = probed.get("url") or ""
                p_title = probed.get("title") or ""
                p_oems = " ".join(probed.get("oem_numbers") or [])
                if target_pn and not _text_matches_part_number(target_pn, f"{p_title} {p_url} {p_oems}"):
                    continue
                if _is_mismatched_accessory(part_ctx, p_title):
                    continue
                for ph in (probed.get("photos") or [])[:4]:
                    if ph.get("image_url") and _is_usable_image_url(ph["image_url"]):
                        probed_dist_photos.append(ph)
                if probed.get("prices") and not _is_marketplace_url(p_url) and not _is_non_shop_url(p_url):
                    _record_quote(dist_quotes_by_key, p_url, probed["prices"][0], probed.get("source") or "", "distributor")

    # 5. OEM cross-reference pricing fallback: if primary PN returned 0 shop prices, query top verified OEM number on Google Shopping
    if not pn and not user_quotes_by_key and not shop_quotes_by_key and not dist_quotes_by_key:
        for oem_code in (draft.get("oem_numbers") or [])[:2]:
            oem_clean = str(oem_code or "").strip()
            if len(normalize_part_number(oem_clean)) < 5 or normalize_part_number(oem_clean) == normalize_part_number(target_pn):
                continue
            oem_shop, _ = search_part_shopping(oem_clean, draft.get("name") or nm, draft.get("manufacturer") or mfg, 8)
            for item in oem_shop:
                u = item.get("url") or ""
                src = item.get("source") or item.get("shop") or ""
                title = item.get("title") or ""
                if _is_marketplace_url(u) or _is_marketplace_source(src):
                    continue
                if not _text_matches_part_number(oem_clean, f"{title} {u}"):
                    continue
                if _is_mismatched_accessory(part_ctx, title):
                    continue
                _record_quote(shop_quotes_by_key, u, item.get("price_num"), item.get("shop") or src, "distributor")
            if shop_quotes_by_key:
                break

    # Merge quotes by priority: user link > Google Shopping commercial listings > verified distributor organic/JSON-LD
    merged_quotes: dict[str, dict] = {}
    for k, q in user_quotes_by_key.items():
        merged_quotes[k] = q
    for k, q in shop_quotes_by_key.items():
        merged_quotes.setdefault(k, q)
    for k, q in dist_quotes_by_key.items():
        merged_quotes.setdefault(k, q)

    price_quotes = sorted(merged_quotes.values(), key=lambda q: q["price_num"])
    # Trim extreme price outliers when 3+ shops are present (e.g. a stray accessory kit or multi-pack)
    if len(price_quotes) >= 3:
        med_p = price_quotes[len(price_quotes) // 2]["price_num"]
        filtered_quotes = [q for q in price_quotes if 0.45 * med_p <= q["price_num"] <= 2.5 * med_p]
        if filtered_quotes:
            price_quotes = filtered_quotes
    price_quotes = price_quotes[:8]

    return price_quotes, probed_dist_photos
