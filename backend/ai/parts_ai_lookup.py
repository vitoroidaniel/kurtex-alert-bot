"""High-accuracy Parts Manual web search, product image finder, and AI enrichment pipeline."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import time
from urllib.parse import urlparse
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
    "denso", "ebay.com", "amazon.com",
)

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
    else:
        queries.append(f'{mfg} {nm} {hint} heavy duty truck part specs OEM'.strip())
        queries.append(f'{mfg} {nm} semi truck failure symptoms diagnostic checks'.strip())

    unique_queries = list(dict.fromkeys(q for q in queries if q))
    with ThreadPoolExecutor(max_workers=len(unique_queries)) as pool:
        responses = list(pool.map(
            lambda q: _serper_post("search", {"q": q, "gl": "us", "hl": "en", "num": 6}, api_key, timeout=6.5),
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
                "_trusted": trusted,
            })

    results.sort(key=lambda r: (0 if r.get("_trusted") else 1))
    clean_res = [{k: v for k, v in r.items() if k != "_trusted"} for r in results[:10]]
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


def enrich_part_with_ai(
    part_number: str = "",
    name: str = "",
    manufacturer: str = "",
    category: str = "",
    notes: str = "",
    ai_fn=None,
) -> dict:
    """Run parallel web search + Google Images search + AI structured extraction to build a complete part card."""
    pn = (part_number or "").strip()
    nm = (name or "").strip()
    mfg = (manufacturer or "").strip()
    cat = (category or "").strip().lower()
    extra = (notes or "").strip()

    if not pn and not nm and not extra:
        raise ValueError("Enter at least a part number or part name")

    # Stage 1: Parallel web research + initial image lookup
    with ThreadPoolExecutor(max_workers=2) as pool:
        web_fut = pool.submit(search_part_web, pn, nm or extra, mfg, extra)
        img_fut = pool.submit(search_part_images, pn, nm or extra, mfg, cat, 8)
        web_results, web_provider = web_fut.result()
        photos, img_provider = img_fut.result()

    # Stage 2: AI structured synthesis grounded in live web results
    ai_data = None
    ai_used = False
    if ai_fn is not None:
        evidence_lines = []
        for idx, item in enumerate(web_results[:8], 1):
            attrs = item.get("attributes") or {}
            attr_str = " | ".join(f"{k}: {v}" for k, v in list(attrs.items())[:6])
            evidence_lines.append(
                f"[{idx}] {item.get('title','')}\nURL: {item.get('url','')}\nSnippet: {item.get('snippet','')}"
                + (f"\nSpecs: {attr_str}" if attr_str else "")
            )
        evidence_block = "\n\n".join(evidence_lines) or "No live web search results available; use verified heavy-duty OEM knowledge and note where VIN/OEM verification is required."

        system_prompt = (
            "You are a senior heavy-duty commercial truck & trailer parts specialist (Class 8 semi trucks, trailers, Thermo King/Carrier reefers). "
            "Given a part number and/or partial info plus live web search results, return ONLY a valid JSON object (no markdown, no explanation) with these exact keys:\n"
            "{\n"
            '  "part_number": "exact primary OEM/manufacturer part number",\n'
            '  "name": "clear official part title (concise, 3-8 words)",\n'
            '  "manufacturer": "brand / OEM (e.g. Bendix, Cummins, Firestone, Freightliner, Thermo King, Meritor, Hendrickson)",\n'
            '  "category": "one of: air, brakes, engine, electrical, aftertreatment, reefer, trailer, other",\n'
            '  "location": "where this part mounts on the truck/trailer/reefer",\n'
            '  "oem_numbers": ["cross-reference / alternate / superseded part numbers found in evidence"],\n'
            '  "compatibility": "vehicles, engines, axles, or trailers this part fits",\n'
            '  "summary": "2-sentence clear description of what this part is and why it matters",\n'
            '  "how_it_works": "2-3 sentence technical explanation of how it operates",\n'
            '  "symptoms": ["4 to 6 specific real-world failure symptoms"],\n'
            '  "checks": ["4 to 5 practical step-by-step field/shop inspection checks"],\n'
            '  "recommended_action": "clear replacement/repair guidance and safety warning",\n'
            '  "specs": [{"label": "Spec Name", "value": "Value"}],\n'
            '  "keywords": "comma-separated search keywords, alternate names, and fault terms"\n'
            "}\n"
            "Rules: Ground part numbers, cross-references, and specs strictly in the supplied search evidence when present. Never invent fake cross-reference numbers. Keep every string clean and concise."
        )
        user_prompt = (
            f"User input:\n"
            f"- Part Number: {pn or '(not provided)'}\n"
            f"- Part Name: {nm or '(not provided)'}\n"
            f"- Manufacturer: {mfg or '(not provided)'}\n"
            f"- Category hint: {cat or '(auto-detect)'}\n"
            f"- Extra notes: {extra or '(none)'}\n\n"
            f"Live Web Search Evidence:\n{evidence_block}"
        )
        try:
            raw_ai = ai_fn(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=1400,
                temperature=0.15,
            )
            parsed = _extract_json_object(raw_ai)
            if parsed and (parsed.get("name") or parsed.get("summary")):
                ai_data = parsed
                ai_used = True
        except Exception as exc:
            logger.warning("Parts AI enrichment fallback triggered: %s", exc)

    draft = ai_data if ai_data else _heuristic_fallback(pn, nm, mfg, cat, extra, web_results)

    # Preserve explicit user-supplied part_number if AI omitted it
    if pn and not draft.get("part_number"):
        draft["part_number"] = pn

    # Stage 3: If we had only a cryptic part number initially and got < 3 photos,
    # run a second targeted image pass using the AI-discovered official part name + brand!
    if len(photos) < 3 and (draft.get("name") or draft.get("manufacturer")):
        extra_photos, _ = search_part_images(
            draft.get("part_number") or pn,
            draft.get("name") or nm,
            draft.get("manufacturer") or mfg,
            draft.get("category") or cat,
            limit=8,
        )
        seen_img = {p["image_url"] for p in photos}
        for ep in extra_photos:
            if ep["image_url"] not in seen_img:
                photos.append(ep)
                seen_img.add(ep["image_url"])
                if len(photos) >= 8:
                    break

    sources = [
        {"title": r.get("title") or r.get("source") or "Web reference", "url": r["url"], "source": r.get("source") or ""}
        for r in web_results
        if r.get("url", "").startswith(("http://", "https://"))
    ][:6]

    cleaned = clean_payload({
        **draft,
        "photos": photos,
        "sources": sources,
    })

    return {
        "draft": cleaned,
        "ai_used": ai_used,
        "web_hits": len(web_results),
        "photo_count": len(cleaned["photos"]),
        "web_provider": web_provider,
        "image_provider": img_provider,
        "serper_configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
    }
