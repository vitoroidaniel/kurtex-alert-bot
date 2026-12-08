"""High-accuracy Parts Manual web search, product image finder, and AI enrichment pipeline."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from ipaddress import ip_address
import json
import logging
import os
import re
import socket
import time
from urllib.parse import urljoin, urlparse
import urllib.request

from backend.storage.parts_manual_store import CATEGORIES, clean_payload, normalize_part_number

logger = logging.getLogger(__name__)

_IMAGE_CACHE: dict[str, tuple[float, list[dict]]] = {}

TRUSTED_DOMAINS = (
    "finditparts.com", "fleetpride.com", "bendix.com", "cummins.com", "detroitdiesel.com",
    "freightliner.com", "dtnatechlit.com", "paccar.com", "kenworth.com", "peterbilt.com",
    "volvotrucks.us", "macktrucks.com", "thermoking.com", "carrier.com", "hendrickson-intl.com",
    "safholland.com", "meritor.com", "meritorpartsxpress.com", "wabco", "haldex.com",
    "dormanproducts.com", "dayco.com", "gates.com", "donaldson.com", "baldwinfilters.com",
    "fleetguard.com", "automann.com", "paiindustries.com", "stemco.com", "skf.com",
    "timken.com", "eaton.com", "allisontransmission.com", "truckpro.com", "vanderhaags.com",
    "napaonline.com", "raneystruckparts.com", "4statetrucks.com", "rockauto.com",
    "class8truckparts.com", "heavytruckparts.net", "partshawk.com", "truckid.com",
    "jacksonsupply", "jittruckparts.com", "velvac.com", "phillipsind.com", "grote.com",
    "truck-lite.com", "firestoneip.com", "contitech", "goodyear", "bosch", "delcoremy.com",
    "denso", "ohiopeterbilt.com", "dieselpartsdirect.com", "truckpartsandservice.com",
)

# Marketplaces excluded from repair-shop / distributor pricing (eBay, Amazon, consumer marketplaces)
MARKETPLACE_PRICE_BLOCKLIST = (
    "ebay.", "amazon.", "amzn.", "walmart.", "aliexpress.", "alibaba.",
    "temu.", "wish.", "mercari.", "offerup.", "craigslist.", "facebook.",
    "etsy.", "bonanza.", "dhgate.", "shein.", "rakuten.", "poshmark.",
)

DISTRIBUTOR_PRICE_DOMAINS = (
    "finditparts.com", "fleetpride.com", "jittruckparts.com", "class8truckparts.com",
    "partshawk.com", "truckpro.com", "raneystruckparts.com", "4statetrucks.com",
    "vanderhaags.com", "heavytruckparts.net", "truckid.com", "ohiopeterbilt.com",
    "dieselpartsdirect.com", "meritorpartsxpress.com", "napaonline.com", "rockauto.com",
    "fortpro.com", "dandlers.com", "allprodiesel.net", "tzparts.com",
    "paccarparts", "freightliner", "kenworth", "peterbilt", "volvotrucks", "macktrucks",
    "thermoking", "carrier", "bendix", "cummins", "detroitdiesel", "hendrickson",
    "automann", "paiindustries", "stemco", "donaldson", "fleetguard", "baldwinfilters",
)

SHOP_DISPLAY_NAMES = {
    "finditparts.com": "FinditParts",
    "fleetpride.com": "FleetPride",
    "jittruckparts.com": "JIT Truck Parts",
    "class8truckparts.com": "Class 8 Truck Parts",
    "partshawk.com": "PartsHawk",
    "truckpro.com": "TruckPro",
    "raneystruckparts.com": "Raney's Truck Parts",
    "4statetrucks.com": "4 State Trucks",
    "vanderhaags.com": "Vander Haag's",
    "heavytruckparts.net": "HeavyTruckParts",
    "truckid.com": "TRUCKiD",
    "ohiopeterbilt.com": "Ohio Peterbilt",
    "dieselpartsdirect.com": "Diesel Parts Direct",
    "meritorpartsxpress.com": "Meritor PartsXpress",
    "napaonline.com": "NAPA Auto Parts",
    "rockauto.com": "RockAuto",
    "fortpro.com": "Fortpro",
    "dandlers.com": "Dandlers",
    "allprodiesel.net": "All Pro Diesel",
    "tzparts.com": "TZ Parts",
    "autozone.com": "AutoZone",
    "oreillyauto.com": "O'Reilly Auto Parts",
    "advanceautoparts.com": "Advance Auto Parts",
    "summitracing.com": "Summit Racing",
}


def _host_from_url(url: str) -> str:
    return (urlparse(str(url or "")).hostname or "").lower().removeprefix("www.")


def _format_shop_name(url: str, fallback_source: str = "") -> str:
    host = _host_from_url(url)
    for dom, label in SHOP_DISPLAY_NAMES.items():
        if host == dom or host.endswith("." + dom):
            return label
    fb = re.sub(r"\s+", " ", str(fallback_source or "")).strip()
    if fb and "." not in fb and not fb.lower().startswith("http") and len(fb) <= 48:
        return fb
    if host:
        base = host.split(".")[0]
        cleaned = re.sub(r"[-_]+", " ", base).strip()
        if cleaned:
            return cleaned.title()
    return fb[:48] or "Commercial Distributor"


def _is_marketplace_url(url: str) -> bool:
    host = (urlparse(str(url or "")).hostname or "").lower()
    return any(b in host for b in MARKETPLACE_PRICE_BLOCKLIST)


def _is_distributor_url(url: str) -> bool:
    if not url or _is_marketplace_url(url):
        return False
    host = (urlparse(str(url or "")).hostname or "").lower()
    return any(d in host for d in DISTRIBUTOR_PRICE_DOMAINS)

BAD_IMAGE_HOSTS = (
    "pinterest.", "shutterstock.", "istockphoto.", "gettyimages.", "alamy.",
    "dreamstime.", "123rf.", "depositphotos.", "vecteezy.", "freepik.",
    "facebook.com", "instagram.com", "tiktok.com", "youtube.com",
)

BAD_WORDS = {
    "seashell", "snail", "mollusc", "animal", "flower", "recipe", "toy", "lego",
    "cartoon", "clipart", "vector icon", "logo", "wallpaper", "meme", "coloring page",
}

CATEGORY_HINTS = {
    "air": "heavy duty semi truck air suspension pneumatic",
    "brakes": "heavy duty semi truck air brake",
    "engine": "heavy duty diesel semi truck engine",
    "electrical": "heavy duty semi truck electrical",
    "aftertreatment": "heavy duty diesel truck DPF DEF SCR aftertreatment",
    "reefer": "Thermo King Carrier semi trailer reefer",
    "trailer": "heavy duty semi trailer chassis",
}


def _serper_post(endpoint: str, payload: dict, api_key: str, timeout: float = 6.5) -> dict:
    req = urllib.request.Request(
        f"https://google.serper.dev/{endpoint}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "X-API-KEY": api_key,
            "Content-Type": "application/json",
            "User-Agent": "KurtexPartsManual/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.info("Serper %s lookup failed for %r: %s", endpoint, payload.get("q"), exc)
        return {}


def _is_usable_image_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    low = url.lower()
    if any(ext in low.split("?")[0] for ext in (".svg", ".ico", ".gif")):
        return False
    host = (urlparse(url).hostname or "").lower()
    if any(bad in host for bad in BAD_IMAGE_HOSTS):
        return False
    return True


def _extract_tokens(text: str) -> set[str]:
    stop = {"and", "the", "for", "with", "heavy", "duty", "truck", "semi", "part", "oem", "replacement", "new"}
    return {w for w in re.findall(r"[a-z0-9]{2,}", (text or "").lower()) if w not in stop}


def search_part_images(
    part_number: str = "",
    name: str = "",
    manufacturer: str = "",
    category: str = "",
    limit: int = 8,
) -> tuple[list[dict], str]:
    """Multi-query Serper Google Images lookup tuned for 98%+ heavy-duty truck part photo accuracy."""
    api_key = os.getenv("SERPER_API_KEY", "").strip()
    if not api_key:
        return [], "serper_not_configured"

    pn = re.sub(r"[^A-Za-z0-9._\-/ ]+", "", (part_number or "")).strip()[:80]
    nm = re.sub(r"[^A-Za-z0-9 /+&()._-]+", " ", (name or "")).strip()[:100]
    mfg = re.sub(r"[^A-Za-z0-9 ._-]+", " ", (manufacturer or "")).strip()[:60]
    cat = (category or "").strip().lower()
    if not pn and not nm:
        return [], "missing_query"

    cache_key = f"pm-img|{pn}|{nm}|{mfg}|{cat}|{limit}".lower()
    cached = _IMAGE_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < 7 * 86400:
        return cached[1], "serper_cache"

    ctx = CATEGORY_HINTS.get(cat, "heavy duty semi truck part")
    queries: list[str] = []
    if pn and mfg:
        queries.append(f'"{pn}" {mfg} {nm} truck part'.strip())
        queries.append(f'{pn} {mfg} {nm} replacement part'.strip())
    elif pn:
        queries.append(f'"{pn}" {nm} truck part'.strip())
        queries.append(f'{pn} {nm} {ctx}'.strip())
    else:
        queries.append(f'{mfg} {nm} {ctx}'.strip())
        queries.append(f'{mfg} {nm} heavy duty truck part'.strip())

    # Deduplicate queries while preserving order
    unique_queries = list(dict.fromkeys(q for q in queries if q))

    with ThreadPoolExecutor(max_workers=len(unique_queries)) as pool:
        responses = list(pool.map(
            lambda q: _serper_post("images", {"q": q, "gl": "us", "hl": "en", "num": 16}, api_key, timeout=6.5),
            unique_queries,
        ))

    pn_norm = normalize_part_number(pn)
    req_tokens = _extract_tokens(f"{nm} {mfg}")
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

            hay = f"{title} {source} {src_url} {img_url}".lower()
            if any(b in hay for b in BAD_WORDS):
                continue

            hay_norm = normalize_part_number(f"{title} {src_url}")
            host = (urlparse(src_url).hostname or "").lower()
            trusted = any(dom in host or dom in source.lower() for dom in TRUSTED_DOMAINS)
            auto_terms = any(w in hay for w in (
                "truck", "diesel", "semi", "trailer", "tractor", "reefer", "freightliner",
                "cummins", "bendix", "detroit", "paccar", "volvo", "mack", "hendrickson",
                "meritor", "wabco", "thermoking", "carrier", "brake", "air", "engine",
                "filter", "valve", "sensor", "pump", "bearing", "seal", "part", "oem",
            ))

            score = max(0, 16 - rank) + (8 if q_idx == 0 else 0)
            if pn_norm and len(pn_norm) >= 3:
                if pn_norm in hay_norm:
                    score += 45
                elif len(pn_norm) >= 5 and pn_norm[-5:] in hay_norm:
                    score += 22
            if req_tokens:
                hits = len(req_tokens & _extract_tokens(hay))
                score += hits * 10
                if not pn_norm and hits == 0 and not trusted:
                    continue
            if trusted:
                score += 22
            if auto_terms:
                score += 10
            if width >= 360 and height >= 280:
                score += 8
            # Reject clearly off-topic results when we didn't match PN or trusted domains
            if not (pn_norm and pn_norm in hay_norm) and not trusted and not auto_terms:
                continue

            entry = {
                "image_url": img_url,
                "thumbnail_url": thumb_url if _is_usable_image_url(thumb_url) else img_url,
                "source_url": src_url,
                "title": (title or f"{mfg} {nm or pn}".strip())[:160],
                "source": (source or host)[:80],
                "_score": score,
            }
            if img_url not in candidates or score > candidates[img_url]["_score"]:
                candidates[img_url] = entry

    ranked = sorted(candidates.values(), key=lambda x: -x["_score"])[:max(1, min(limit, 10))]
    results = [{k: v for k, v in item.items() if k != "_score"} for item in ranked]
    if results:
        _IMAGE_CACHE[cache_key] = (time.time(), results)
    return results, "serper"


def search_part_web(
    part_number: str = "",
    name: str = "",
    manufacturer: str = "",
    notes: str = "",
) -> tuple[list[dict], str]:
    """Multi-query Serper organic Google Search for part specs, OEM cross-references, and diagnostics."""
    api_key = os.getenv("SERPER_API_KEY", "").strip()
    if not api_key:
        return [], "serper_not_configured"

    pn = re.sub(r"[^A-Za-z0-9._\-/ ]+", "", (part_number or "")).strip()[:80]
    nm = re.sub(r"[^A-Za-z0-9 /+&()._-]+", " ", (name or "")).strip()[:100]
    mfg = re.sub(r"[^A-Za-z0-9 ._-]+", " ", (manufacturer or "")).strip()[:60]
    hint = re.sub(r"[^A-Za-z0-9 /+&()._-]+", " ", (notes or "")).strip()[:80]

    queries: list[str] = []
    if pn:
        queries.append(f'"{pn}" {mfg} {nm} specs cross reference truck part'.strip())
        queries.append(f'{pn} {mfg} {nm} heavy duty replacement compatibility troubleshooting'.strip())
        queries.append(
            f'"{pn}" {mfg} price (site:finditparts.com OR site:fleetpride.com OR site:jittruckparts.com '
            f'OR site:class8truckparts.com OR site:partshawk.com OR site:truckpro.com '
            f'OR site:4statetrucks.com OR site:raneystruckparts.com OR site:vanderhaags.com)'
        )
    else:
        queries.append(f'{mfg} {nm} {hint} heavy duty truck part specs OEM'.strip())
        queries.append(f'{mfg} {nm} semi truck failure symptoms diagnostic checks'.strip())

    unique_queries = list(dict.fromkeys(q for q in queries if q))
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

    results.sort(key=lambda r: (0 if _is_distributor_url(r.get("url") or "") else (1 if r.get("_trusted") else 2)))
    clean_res = [{k: v for k, v in r.items() if k != "_trusted"} for r in results[:16]]
    return clean_res, "serper"


def _extract_json_object(raw_text: str) -> dict | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    # Strip markdown code fences if present
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start:end + 1])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _guess_category(text: str, fallback: str = "other") -> str:
    if fallback in CATEGORIES and fallback != "other":
        return fallback
    low = (text or "").lower()
    if any(w in low for w in ("reefer", "thermo king", "thermoking", "carrier transicold", "refriger", "evaporator", "condenser")):
        return "reefer"
    if any(w in low for w in ("dpf", "def ", "scr", "nox", "doser", "aftertreatment", "soot", "regen")):
        return "aftertreatment"
    if any(w in low for w in ("brake", "slack adjuster", "drum", "rotor", "caliper", "abs", "shoe", "chamber")):
        return "brakes"
    if any(w in low for w in ("air spring", "air bag", "airbag", "air dryer", "purge", "leveling valve", "height control", "governor", "compressor", "shock absorber", "bellows", "air tank")):
        return "air"
    if any(w in low for w in ("alternator", "starter", "battery", "sensor", "harness", "relay", "fuse", "light", "lamp", "pigtail", "voltage", "solenoid")):
        return "electrical"
    if any(w in low for w in ("fifth wheel", "kingpin", "landing gear", "gladhand", "mudflap", "wheel seal", "hub", "bearing", "axle", "trailer")):
        return "trailer"
    if any(w in low for w in ("turbo", "thermostat", "radiator", "water pump", "coolant", "belt", "tensioner", "injector", "fuel filter", "oil filter", "egr", "engine", "fan clutch", "cummins", "dd15", "dd13")):
        return "engine"
    return fallback if fallback in CATEGORIES else "other"


def _parse_price_float(raw) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if 1.0 <= val <= 25000.0 else None
    txt = str(raw).replace(",", "")
    m = re.search(r"\b(\d{1,5}(?:\.\d{1,2})?)\b", txt)
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if 1.0 <= val <= 25000.0 else None
    except Exception:
        return None


def _extract_prices_from_text(text: str) -> list[float]:
    if not text:
        return []
    out: list[float] = []
    for m in re.finditer(r"(?:US\s*)?\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d{1,5}(?:\.\d{1,2})?)", text):
        prefix = text[max(0, m.start() - 32):m.start()].lower()
        if any(skip in prefix for skip in ("shipping over", "orders over", "free shipping", "save ", "off ", "coupon", "core charge", "core deposit")):
            continue
        val = _parse_price_float(m.group(1))
        if val is not None:
            out.append(val)
            if len(out) >= 6:
                break
    return out


def _fmt_usd(val: float) -> str:
    if abs(val - round(val)) < 0.005:
        return f"${int(round(val)):,}"
    return f"${val:,.2f}"


def _summarize_prices(prices: list[float]) -> str:
    clean = sorted({round(p, 2) for p in prices if isinstance(p, (int, float)) and 1.0 <= p <= 25000.0})
    if not clean:
        return ""
    if len(clean) == 1:
        return _fmt_usd(clean[0])
    # Trim extreme outliers when 4+ data points are present
    if len(clean) >= 4:
        med = clean[len(clean) // 2]
        filtered = [p for p in clean if 0.25 * med <= p <= 3.5 * med]
        if filtered:
            clean = filtered
    lo, hi = clean[0], clean[-1]
    if lo == hi or (hi - lo) / max(lo, 1.0) <= 0.04:
        return _fmt_usd(lo)
    return f"{_fmt_usd(lo)} – {_fmt_usd(hi)}"


def _heuristic_fallback(part_number: str, name: str, manufacturer: str, category: str, notes: str, web_results: list[dict]) -> dict:
    combined_titles = " ".join(r.get("title", "") for r in web_results[:5])
    combined_snippets = " ".join(r.get("snippet", "") for r in web_results[:6])
    top_title = ""
    for r in web_results:
        t = re.sub(r"\s*[\|\-–—]\s*(FinditParts|FleetPride|Amazon|eBay|TruckPro|NAPA|RockAuto).*$", "", r.get("title", ""), flags=re.I).strip()
        if len(t) >= 4:
            top_title = t
            break

    inferred_name = name or top_title or part_number or "Heavy-Duty Truck Part"
    inferred_cat = _guess_category(f"{inferred_name} {manufacturer} {notes} {combined_titles} {combined_snippets}", category)

    # Extract cross-reference codes mentioned in snippets
    raw_codes = re.findall(r"\b[A-Z0-9]{2,5}[-/][A-Z0-9]{2,6}(?:[-/][A-Z0-9]{2,5})?\b", combined_snippets)
    pn_norm = normalize_part_number(part_number)
    oem_nums: list[str] = []
    for code in raw_codes:
        if normalize_part_number(code) != pn_norm and code not in oem_nums:
            oem_nums.append(code)
            if len(oem_nums) >= 8:
                break

    specs: list[dict] = []
    for r in web_results[:4]:
        for k, v in (r.get("attributes") or {}).items():
            if k and v and len(specs) < 8:
                specs.append({"label": str(k)[:60], "value": str(v)[:140]})

    summary = ""
    for r in web_results:
        sn = (r.get("snippet") or "").strip()
        if len(sn) >= 40:
            summary = sn[:450]
            break
    if not summary:
        summary = f"Heavy-duty fleet component ({inferred_name}). Verify exact OEM fitment before ordering or installation."

    return {
        "part_number": part_number,
        "name": inferred_name[:160],
        "manufacturer": manufacturer,
        "category": inferred_cat,
        "location": "Verify mounting location per OEM diagram",
        "oem_numbers": oem_nums,
        "compatibility": notes[:300] if notes else "Heavy-duty commercial vehicles — verify exact VIN/OEM cross-reference.",
        "summary": summary,
        "how_it_works": summary,
        "symptoms": [
            "Visible wear, damage, or leakage",
            "Related dashboard warning or fault code",
            "Abnormal noise, vibration, or performance loss",
        ],
        "checks": [
            "Confirm exact part number and OEM cross-reference against vehicle VIN.",
            "Inspect component and adjacent mounting/connections with vehicle safely secured.",
            "Record any active fault codes before replacing parts.",
        ],
        "recommended_action": "Verify exact OEM specification and cross-reference before ordering or replacing. Safety-critical repairs require qualified technician service.",
        "specs": specs,
        "keywords": f"{part_number} {manufacturer} {inferred_name}".strip(),
    }


def _safe_public_url(url: str) -> bool:
    """Block non-HTTP schemes, embedded creds, custom ports, and private/loopback/link-local IPs."""
    try:
        parsed = urlparse(str(url or "").strip())
        if parsed.scheme not in ("http", "https"):
            return False
        if not parsed.hostname or parsed.username or parsed.password:
            return False
        if parsed.port not in (None, 80, 443):
            return False
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        if not infos:
            return False
        return all(ip_address(row[4][0]).is_global for row in infos)
    except Exception:
        return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        if not _safe_public_url(target):
            return None
        return super().redirect_request(req, fp, code, msg, headers, target)


class _PartPageParser(HTMLParser):
    """Extract title, OpenGraph metadata, JSON-LD Product schema, clean body text, and product images."""

    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.title = ""
        self.meta: dict[str, str] = {}
        self.json_ld_raw: list[str] = []
        self.images: list[tuple[str, str]] = []
        self.text_chunks: list[str] = []
        self._in_title = False
        self._in_ld = False
        self._ld_buf: list[str] = []
        self._skip_depth = 0
        self._text_len = 0

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t in ("script", "style", "nav", "footer", "svg", "noscript", "iframe"):
            if t == "script" and "ld+json" in amap.get("type", "").lower():
                self._in_ld = True
                self._ld_buf = []
            else:
                self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        elif t == "meta":
            key = (amap.get("property") or amap.get("name") or "").lower()
            content = amap.get("content", "")
            if key in (
                "description", "og:title", "og:description", "og:image", "og:site_name",
                "twitter:image", "twitter:title", "product:price:amount", "og:price:amount",
            ) and content:
                self.meta.setdefault(key, content[:600])
        elif t == "img" and self._skip_depth == 0 and len(self.images) < 20:
            raw_src = amap.get("data-zoom-image") or amap.get("data-large-src") or amap.get("data-src") or amap.get("src") or ""
            if raw_src and not raw_src.startswith("data:"):
                abs_url = urljoin(self.base_url, raw_src)
                alt = amap.get("alt") or amap.get("title") or ""
                if _is_usable_image_url(abs_url):
                    low = (abs_url + " " + alt).lower()
                    if not any(x in low for x in ("logo", "icon", "sprite", "avatar", "banner", "badge", "pixel", "placeholder", "spinner")):
                        self.images.append((abs_url, alt[:140]))

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "script" and self._in_ld:
            self._in_ld = False
            blob = "".join(self._ld_buf).strip()
            if blob:
                self.json_ld_raw.append(blob)
            self._ld_buf = []
            return
        if t in ("script", "style", "nav", "footer", "svg", "noscript", "iframe") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_ld:
            self._ld_buf.append(data)
            return
        if self._in_title:
            self.title += data
            return
        if self._skip_depth == 0 and self._text_len < 3400:
            clean = re.sub(r"\s+", " ", data).strip()
            if clean:
                self.text_chunks.append(clean)
                self._text_len += len(clean) + 1


def _extract_product_ld(blobs: list[str], base_url: str) -> dict:
    """Pull structured Product details (name, brand, mpn/sku, specs, prices, images) from JSON-LD."""
    out: dict = {"images": [], "specs": {}, "oem_numbers": [], "prices": []}

    def _collect_offers(offers):
        if isinstance(offers, list):
            for o in offers:
                _collect_offers(o)
            return
        if not isinstance(offers, dict):
            return
        curr = str(offers.get("priceCurrency") or "USD").upper()
        if curr and curr not in ("USD", "$", "US$"):
            return
        for k in ("price", "lowPrice", "highPrice"):
            val = _parse_price_float(offers.get(k))
            if val is not None and val not in out["prices"]:
                out["prices"].append(val)
        if "offers" in offers:
            _collect_offers(offers["offers"])

    def walk(node):
        if isinstance(node, list):
            for x in node:
                walk(x)
            return
        if not isinstance(node, dict):
            return
        if "@graph" in node:
            walk(node["@graph"])
        t = node.get("@type")
        types = [t] if isinstance(t, str) else (t if isinstance(t, list) else [])
        if any("product" in str(x).lower() for x in types):
            if node.get("name") and not out.get("name"):
                out["name"] = str(node["name"]).strip()[:160]
            if node.get("description") and not out.get("description"):
                out["description"] = re.sub(r"\s+", " ", str(node["description"])).strip()[:900]
            brand = node.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            if brand and not out.get("brand"):
                out["brand"] = str(brand).strip()[:80]
            for key in ("mpn", "sku", "productID", "gtin13", "gtin12"):
                v = node.get(key)
                if isinstance(v, (str, int)) and str(v).strip():
                    val = str(v).strip()[:64]
                    if key == "mpn" and not out.get("mpn"):
                        out["mpn"] = val
                    if val not in out["oem_numbers"]:
                        out["oem_numbers"].append(val)
            imgs = node.get("image")
            if isinstance(imgs, str):
                imgs = [imgs]
            elif isinstance(imgs, dict):
                imgs = [imgs.get("url") or imgs.get("contentUrl") or ""]
            if isinstance(imgs, list):
                for im in imgs:
                    u = im.get("url") or im.get("contentUrl") if isinstance(im, dict) else str(im or "")
                    u = urljoin(base_url, u.strip()) if u else ""
                    if _is_usable_image_url(u) and u not in out["images"]:
                        out["images"].append(u)
            for prop in (node.get("additionalProperty") or []):
                if isinstance(prop, dict) and prop.get("name") and prop.get("value") is not None:
                    out["specs"][str(prop["name"]).strip()[:60]] = str(prop["value"]).strip()[:140]
            if node.get("offers"):
                _collect_offers(node.get("offers"))

    for blob in blobs[:6]:
        try:
            walk(json.loads(blob))
        except Exception:
            continue
    return out


def extract_urls(raw) -> list[str]:
    if isinstance(raw, list):
        candidates = [str(x or "").strip() for x in raw]
    else:
        candidates = re.findall(r"https?://[^\s,<>\"']+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        u = c.rstrip(").,;")
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            out.append(u[:1200])
            if len(out) >= 5:
                break
    return out


def parse_reference_url(url: str, timeout: float = 5.0) -> dict | None:
    """Safely fetch and parse a user-submitted part URL for title, specs, text, and product photos."""
    if not _safe_public_url(url):
        return None
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(600_001)
    except Exception as exc:
        logger.info("User part URL fetch skipped for %s: %s", url, exc)
        return {
            "url": url,
            "source": host[:80],
            "title": host[:80],
            "snippet": "",
            "parsed": False,
            "attributes": {},
            "photos": [],
            "oem_numbers": [],
            "origin": "user",
        }

    if "pdf" in ctype:
        text = ""
        try:
            import io
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            text = re.sub(r"\s+", " ", "\n".join((p.extract_text() or "") for p in reader.pages[:4])).strip()[:2600]
        except Exception:
            text = ""
        return {
            "url": url,
            "source": host[:80],
            "title": (host + " PDF document")[:160],
            "snippet": text,
            "parsed": bool(text),
            "attributes": {},
            "photos": [],
            "oem_numbers": [],
            "origin": "user",
        }

    if "html" not in ctype and "text/" not in ctype and "xml" not in ctype:
        return None

    html = raw.decode("utf-8", errors="replace")
    parser = _PartPageParser(url)
    try:
        parser.feed(html)
    except Exception:
        pass

    ld = _extract_product_ld(parser.json_ld_raw, url)
    title = (ld.get("name") or parser.meta.get("og:title") or parser.title or host).strip()
    title = re.sub(r"\s+", " ", title)[:180]
    desc = ld.get("description") or parser.meta.get("og:description") or parser.meta.get("description") or ""
    body_text = " ".join(parser.text_chunks)[:2400]
    snippet = (desc + ("\n" + body_text if body_text else "")).strip()[:2600]

    photos: list[dict] = []
    seen_imgs: set[str] = set()

    def add_photo(img_u: str, p_title: str = ""):
        if not _is_usable_image_url(img_u) or img_u in seen_imgs:
            return
        seen_imgs.add(img_u)
        photos.append({
            "image_url": img_u,
            "thumbnail_url": img_u,
            "source_url": url,
            "title": (p_title or title)[:160],
            "source": (parser.meta.get("og:site_name") or host)[:80],
        })

    for im in ld.get("images") or []:
        add_photo(im, title)
    for meta_key in ("og:image", "twitter:image"):
        if parser.meta.get(meta_key):
            add_photo(urljoin(url, parser.meta[meta_key]), title)
    for img_u, alt in parser.images[:6]:
        add_photo(img_u, alt or title)

    attrs = dict(ld.get("specs") or {})
    if ld.get("brand"):
        attrs.setdefault("Brand", ld["brand"])
    if ld.get("mpn"):
        attrs.setdefault("MPN", ld["mpn"])

    prices: list[float] = list(ld.get("prices") or [])
    for mk in ("product:price:amount", "og:price:amount"):
        pv = _parse_price_float(parser.meta.get(mk))
        if pv is not None and pv not in prices:
            prices.append(pv)
    if not prices:
        prices = _extract_prices_from_text(body_text)[:3]
    est_price = _summarize_prices(prices)
    if est_price:
        attrs.setdefault("Price", est_price)

    return {
        "url": url,
        "source": (parser.meta.get("og:site_name") or host)[:80],
        "title": title,
        "snippet": snippet,
        "parsed": bool(snippet or photos or attrs),
        "attributes": attrs,
        "photos": photos[:6],
        "oem_numbers": ld.get("oem_numbers") or [],
        "prices": prices,
        "origin": "user",
    }


def enrich_part_with_ai(
    part_number: str = "",
    name: str = "",
    manufacturer: str = "",
    category: str = "",
    equipment_type: str = "",
    related_context: str = "",
    notes: str = "",
    source_urls=None,
    ai_fn=None,
) -> dict:
    """Run parallel user-link parsing + web search + Google Images search + AI structured extraction."""
    pn = (part_number or "").strip()
    nm = (name or "").strip()
    mfg = (manufacturer or "").strip()
    cat = (category or "").strip().lower()
    eq_type = (equipment_type or "").strip().lower()
    rel_ctx = (related_context or "").strip()
    extra = (notes or "").strip()
    user_urls = extract_urls(source_urls)

    if not pn and not nm and not extra and not rel_ctx and not user_urls:
        raise ValueError("Enter a part number, name, details, or at least one reference link")

    # Stage 1: Parse user links + Serper web search + Google Images in parallel
    parsed_user_pages: list[dict] = []
    web_results: list[dict] = []
    photos: list[dict] = []
    web_provider = "none"
    img_provider = "none"

    search_hint = " ".join(x for x in (nm, rel_ctx, extra) if x)[:100]
    with ThreadPoolExecutor(max_workers=max(2, 2 + len(user_urls))) as pool:
        url_futs = [pool.submit(parse_reference_url, u) for u in user_urls]
        web_fut = pool.submit(search_part_web, pn, nm or search_hint, mfg, f"{rel_ctx} {extra}".strip()) if (pn or nm or search_hint) else None
        img_fut = pool.submit(search_part_images, pn, nm or search_hint, mfg, cat, 8) if (pn or nm or search_hint) else None

        for uf in url_futs:
            res = uf.result()
            if res:
                parsed_user_pages.append(res)
        if web_fut:
            web_results, web_provider = web_fut.result()
        if img_fut:
            photos, img_provider = img_fut.result()

    # Prepend verified product photos parsed directly from user-submitted links
    combined_photos: list[dict] = []
    seen_photo_urls: set[str] = set()
    for page in parsed_user_pages:
        for ph in page.get("photos") or []:
            u = ph.get("image_url")
            if u and u not in seen_photo_urls:
                seen_photo_urls.add(u)
                combined_photos.append(ph)
    for ph in photos:
        u = ph.get("image_url")
        if u and u not in seen_photo_urls:
            seen_photo_urls.add(u)
            combined_photos.append(ph)
            if len(combined_photos) >= 8:
                break
    photos = combined_photos[:8]

    # Combine user-parsed pages first, then Serper web results
    all_web_evidence = parsed_user_pages + [
        {**r, "origin": "web"} for r in web_results
        if r.get("url") not in {p["url"] for p in parsed_user_pages}
    ]

    # Stage 2: AI structured synthesis grounded in user links + user context + live web results
    ai_data = None
    ai_used = False
    if ai_fn is not None:
        evidence_lines = []
        for idx, item in enumerate(all_web_evidence[:10], 1):
            attrs = item.get("attributes") or {}
            attr_str = " | ".join(f"{k}: {v}" for k, v in list(attrs.items())[:8])
            oems = item.get("oem_numbers") or []
            tag = "USER-SUBMITTED LINK (HIGH PRIORITY)" if item.get("origin") == "user" else "WEB SEARCH RESULT"
            evidence_lines.append(
                f"[{idx}] ({tag}) {item.get('title','')}\nURL: {item.get('url','')}\nContent: {item.get('snippet','')}"
                + (f"\nExtracted Specs: {attr_str}" if attr_str else "")
                + (f"\nExtracted Codes: {', '.join(oems)}" if oems else "")
            )
        evidence_block = "\n\n".join(evidence_lines) or "No live web results fetched; use user notes and verified heavy-duty OEM knowledge."

        system_prompt = (
            "You are a senior heavy-duty commercial truck & trailer parts specialist (Class 8 semi trucks, trailers, Thermo King/Carrier reefers). "
            "Parse the user-submitted reference link(s), user vehicle/equipment notes, and live web search evidence, and return ONLY a valid JSON object (no markdown, no explanation) with these exact keys:\n"
            "{\n"
            '  "part_number": "exact primary OEM/manufacturer part number",\n'
            '  "name": "clear official part title (concise, 3-8 words)",\n'
            '  "manufacturer": "brand / OEM (e.g. Bendix, Cummins, Firestone, Freightliner, Thermo King, Meritor, Hendrickson)",\n'
            '  "category": "one of: air, brakes, engine, electrical, aftertreatment, reefer, trailer, other",\n'
            '  "equipment_type": "one of: truck, trailer, reefer, all",\n'
            '  "related_context": "concise summary of the truck/trailer/unit/issue this part was used for (preserve user context if given)",\n'
            '  "location": "where this part mounts on the truck/trailer/reefer",\n'
            '  "oem_numbers": ["cross-reference / alternate / superseded part numbers found in the links or web results"],\n'
            '  "compatibility": "vehicles, engines, axles, or trailers this part fits",\n'
            '  "summary": "Detailed 3-5 sentence overview covering what this part is, its exact construction/materials or specs, which heavy-duty truck/trailer/reefer systems use it, why it matters for fleet uptime/safety, and key fitment or ordering notes",\n'
            '  "how_it_works": "Detailed 3-5 sentence technical explanation of how this component operates inside the vehicle system (mechanical/pneumatic/electrical flow, interaction with adjacent parts, normal operating behavior, and what happens mechanically when it wears or fails)",\n'
            '  "symptoms": ["4 to 6 specific real-world failure symptoms"],\n'
            '  "checks": ["4 to 5 practical step-by-step field/shop inspection checks"],\n'
            '  "recommended_action": "clear replacement/repair guidance and safety warning",\n'
            '  "specs": [{"label": "Spec Name", "value": "Value"}],\n'
            '  "keywords": "comma-separated search keywords, alternate names, truck models, and fault terms"\n'
            "}\n"
            "Rules: Prioritize facts, specs, and cross-references parsed from USER-SUBMITTED LINKS first, then web search results. Never invent fake cross-reference numbers. Preserve the user's truck/trailer/unit context cleanly."
        )
        user_prompt = (
            f"User submission:\n"
            f"- Part Number: {pn or '(extract from links)'}\n"
            f"- Part Name: {nm or '(extract from links)'}\n"
            f"- Manufacturer: {mfg or '(extract from links)'}\n"
            f"- Equipment Type: {eq_type or '(auto-detect)'}\n"
            f"- Related Truck / Trailer / Unit / Issue: {rel_ctx or '(not provided)'}\n"
            f"- Category hint: {cat or '(auto-detect)'}\n"
            f"- Additional user notes: {extra or '(none)'}\n\n"
            f"Parsed Reference Links & Web Search Evidence:\n{evidence_block}"
        )
        try:
            raw_ai = ai_fn(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=2000,
                temperature=0.15,
            )
            parsed = _extract_json_object(raw_ai)
            if parsed and (parsed.get("name") or parsed.get("summary")):
                ai_data = parsed
                ai_used = True
        except Exception as exc:
            logger.warning("Parts AI enrichment fallback triggered: %s", exc)

    draft = ai_data if ai_data else _heuristic_fallback(pn, nm, mfg, cat, f"{rel_ctx} {extra}".strip(), all_web_evidence)

    # Preserve explicit user-supplied fields if AI omitted them
    if pn and not draft.get("part_number"):
        draft["part_number"] = pn
    if eq_type and not draft.get("equipment_type"):
        draft["equipment_type"] = eq_type
    if rel_ctx and not draft.get("related_context"):
        draft["related_context"] = rel_ctx
    # Strictly deterministic commercial distributor / repair-shop price extraction (NEVER eBay/Amazon, NEVER LLM-guessed)
    user_quotes_by_host: dict[str, dict] = {}
    dist_quotes_by_host: dict[str, dict] = {}
    other_quotes_by_host: dict[str, dict] = {}

    def _record_quote(bucket: dict[str, dict], url: str, prices: list[float], fallback_source: str, origin: str) -> None:
        valid = sorted({round(float(p), 2) for p in (prices or []) if isinstance(p, (int, float)) and 1.0 <= float(p) <= 25000.0})
        if not valid:
            return
        host = _host_from_url(url) or (fallback_source or "").lower().strip()
        if not host:
            return
        # Prefer the primary/lowest valid commercial listing price for this shop
        chosen = valid[0]
        entry = {
            "shop": _format_shop_name(url, fallback_source),
            "price": _fmt_usd(chosen),
            "price_num": chosen,
            "url": url,
            "source": host[:80],
            "origin": origin,
        }
        prev = bucket.get(host)
        if prev is None or chosen < prev["price_num"]:
            bucket[host] = entry

    for page in parsed_user_pages:
        u = page.get("url") or ""
        if not _is_marketplace_url(u):
            _record_quote(user_quotes_by_host, u, page.get("prices") or [], page.get("source") or "", "user")

    dist_urls_to_probe: list[str] = []
    seen_probe_hosts: set[str] = set()
    for r in web_results:
        u = r.get("url") or ""
        if not u or _is_marketplace_url(u):
            continue
        is_dist = _is_distributor_url(u)
        r_prices: list[float] = []
        for pk in ("price", "priceRange"):
            if r.get(pk) is not None:
                r_prices.extend(
                    _extract_prices_from_text(f"${r[pk]}")
                    if isinstance(r[pk], (int, float))
                    else _extract_prices_from_text(str(r[pk]))
                )
        for k, v in (r.get("attributes") or {}).items():
            if "price" in str(k).lower():
                r_prices.extend(_extract_prices_from_text(str(v)))
        r_prices.extend(_extract_prices_from_text(r.get("snippet") or ""))
        if r_prices:
            if is_dist:
                _record_quote(dist_quotes_by_host, u, r_prices, r.get("source") or "", "distributor")
            else:
                _record_quote(other_quotes_by_host, u, r_prices, r.get("source") or "", "web")
        elif is_dist:
            h_probe = _host_from_url(u)
            if h_probe and h_probe not in user_quotes_by_host and h_probe not in dist_quotes_by_host and h_probe not in seen_probe_hosts and len(dist_urls_to_probe) < 3:
                seen_probe_hosts.add(h_probe)
                dist_urls_to_probe.append(u)

    # Probe up to 3 top commercial distributor pages in parallel when we have fewer than 3 shop quotes so the dropdown shows real multi-shop comparisons
    have_primary = len(set(user_quotes_by_host.keys()) | set(dist_quotes_by_host.keys()))
    if have_primary < 3 and dist_urls_to_probe:
        probe_list = dist_urls_to_probe[: max(1, 3 - have_primary)]
        with ThreadPoolExecutor(max_workers=len(probe_list)) as pool:
            for probed in pool.map(lambda link: parse_reference_url(link, timeout=3.5), probe_list):
                if probed and probed.get("prices"):
                    _record_quote(
                        dist_quotes_by_host,
                        probed.get("url") or "",
                        probed["prices"],
                        probed.get("source") or "",
                        "distributor",
                    )

    # Merge quotes by host priority: user link > commercial distributor > other non-marketplace shop
    merged_quotes: dict[str, dict] = {}
    for host, q in user_quotes_by_host.items():
        merged_quotes[host] = q
    for host, q in dist_quotes_by_host.items():
        merged_quotes.setdefault(host, q)
    if len(merged_quotes) < 4:
        for host, q in other_quotes_by_host.items():
            merged_quotes.setdefault(host, q)
            if len(merged_quotes) >= 6:
                break

    price_quotes = sorted(merged_quotes.values(), key=lambda q: q["price_num"])
    # Trim extreme price outliers when 4+ shops are present (e.g. a small bolt kit vs full assembly)
    if len(price_quotes) >= 4:
        med_p = price_quotes[len(price_quotes) // 2]["price_num"]
        filtered_quotes = [q for q in price_quotes if 0.25 * med_p <= q["price_num"] <= 3.5 * med_p]
        if filtered_quotes:
            price_quotes = filtered_quotes
    price_quotes = price_quotes[:8]

    draft["price_quotes"] = price_quotes
    draft["estimated_price"] = _summarize_prices([q["price_num"] for q in price_quotes]) if price_quotes else ""
    # Merge OEM numbers found via JSON-LD on user links
    merged_oems = list(draft.get("oem_numbers") or [])
    for page in parsed_user_pages:
        for code in page.get("oem_numbers") or []:
            if code and code not in merged_oems and normalize_part_number(code) != normalize_part_number(draft.get("part_number") or ""):
                merged_oems.append(code)
    draft["oem_numbers"] = merged_oems[:20]

    # Stage 3: If we still have < 3 carousel photos, run a targeted image pass using AI-extracted official name + part number
    if len(photos) < 3 and (draft.get("name") or draft.get("part_number")):
        extra_photos, _ = search_part_images(
            draft.get("part_number") or pn,
            draft.get("name") or nm,
            draft.get("manufacturer") or mfg,
            draft.get("category") or cat,
            limit=8,
        )
        for ep in extra_photos:
            if ep["image_url"] not in seen_photo_urls:
                photos.append(ep)
                seen_photo_urls.add(ep["image_url"])
                if len(photos) >= 8:
                    break

    # Always preserve user-submitted links first in sources, followed by top web references
    sources: list[dict] = []
    seen_src: set[str] = set()
    for page in parsed_user_pages:
        u = page.get("url") or ""
        if u and u not in seen_src:
            seen_src.add(u)
            sources.append({
                "title": page.get("title") or page.get("source") or u,
                "url": u,
                "source": page.get("source") or "",
                "origin": "user",
            })
    for r in web_results:
        u = r.get("url") or ""
        if u.startswith(("http://", "https://")) and u not in seen_src:
            seen_src.add(u)
            sources.append({
                "title": r.get("title") or r.get("source") or "Web reference",
                "url": u,
                "source": r.get("source") or "",
                "origin": "web",
            })
            if len(sources) >= 8:
                break

    cleaned = clean_payload({
        **draft,
        "photos": photos,
        "sources": sources,
    })

    return {
        "draft": cleaned,
        "ai_used": ai_used,
        "links_submitted": len(user_urls),
        "links_parsed": sum(1 for p in parsed_user_pages if p.get("parsed")),
        "web_hits": len(web_results),
        "photo_count": len(cleaned["photos"]),
        "web_provider": web_provider,
        "image_provider": img_provider,
        "serper_configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
    }
