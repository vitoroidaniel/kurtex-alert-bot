"""Shared Parts Manual identity, validation, serialization and search rules."""
from difflib import SequenceMatcher
import json
import re

CATEGORIES = ("air", "brakes", "engine", "electrical", "aftertreatment", "reefer", "trailer", "other")
EQUIPMENT_TYPES = ("", "truck", "trailer", "reefer", "all")

def normalize_part_number(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _clean_text(value, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _clean_multiline(value, limit: int = 2000) -> str:
    return str(value or "").strip()[:limit]


def _clean_str_list(raw, max_items: int = 15, max_len: int = 260) -> list[str]:
    if isinstance(raw, str):
        raw = [x.strip() for x in re.split(r"[\r\n,]+", raw) if x.strip()]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        txt = _clean_text(item, max_len)
        if not txt:
            continue
        key = txt.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(txt)
        if len(out) >= max_items:
            break
    return out


def _clean_specs(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = _clean_text(item.get("label") or item.get("name"), 80)
        value = _clean_text(item.get("value"), 180)
        if not label or not value:
            continue
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({"label": label, "value": value})
        if len(out) >= 20:
            break
    return out


def _safe_http_url(url: str) -> str:
    u = str(url or "").strip()
    if len(u) > 1200 or any(ch in u for ch in ("\r", "\n", "\x00", " ")):
        return ""
    if not u.startswith(("http://", "https://")):
        return ""
    return u


def _clean_photos(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            img = _safe_http_url(item)
            if not img or img in seen:
                continue
            seen.add(img)
            out.append({"image_url": img, "thumbnail_url": img, "source_url": img, "title": "", "source": ""})
        elif isinstance(item, dict):
            img = _safe_http_url(item.get("image_url") or item.get("url") or "")
            if not img or img in seen:
                continue
            seen.add(img)
            thumb = _safe_http_url(item.get("thumbnail_url") or "") or img
            src_url = _safe_http_url(item.get("source_url") or "") or img
            out.append({
                "image_url": img,
                "thumbnail_url": thumb,
                "source_url": src_url,
                "title": _clean_text(item.get("title"), 160),
                "source": _clean_text(item.get("source"), 80),
            })
        if len(out) >= 10:
            break
    return out


def _clean_sources(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            url = _safe_http_url(item)
            if not url or url in seen:
                continue
            seen.add(url)
            out.append({"title": url[:160], "url": url, "source": "", "origin": "user"})
        elif isinstance(item, dict):
            url = _safe_http_url(item.get("url") or item.get("link") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            entry = {
                "title": _clean_text(item.get("title") or url, 160),
                "url": url,
                "source": _clean_text(item.get("source"), 80),
            }
            if item.get("origin") in ("user", "web"):
                entry["origin"] = item["origin"]
            out.append(entry)
        if len(out) >= 10:
            break
    return out


def _clean_price_quotes(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, float]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        shop = _clean_text(item.get("shop") or item.get("source"), 80)
        price_txt = _clean_text(item.get("price"), 30)
        price_num_raw = item.get("price_num")
        try:
            price_num = round(float(price_num_raw), 2) if price_num_raw is not None else 0.0
        except Exception:
            price_num = 0.0
        if price_num <= 0.0 and price_txt:
            m = re.search(r"(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d{1,5}(?:\.\d{1,2})?)", price_txt)
            if m:
                try:
                    price_num = round(float(m.group(1).replace(",", "")), 2)
                except Exception:
                    price_num = 0.0
        if not shop or not price_txt or not (1.0 <= price_num <= 25000.0):
            continue
        url = _safe_http_url(item.get("url") or "")
        source = _clean_text(item.get("source"), 80)
        origin = item.get("origin") if item.get("origin") in ("user", "distributor", "web") else "distributor"
        key = (shop.lower(), price_num)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "shop": shop,
            "price": price_txt,
            "price_num": price_num,
            "url": url,
            "source": source,
            "origin": origin,
        })
        if len(out) >= 10:
            break
    out.sort(key=lambda q: q["price_num"])
    return out


def clean_payload(body: dict) -> dict:
    if not isinstance(body, dict):
        raise ValueError("Invalid part payload")
    name = _clean_text(body.get("name"), 160)
    part_number = _clean_text(body.get("part_number"), 80)
    if not name and part_number:
        name = part_number
    if not name:
        raise ValueError("Part name or part number is required")
    cat = _clean_text(body.get("category"), 30).lower()
    if cat not in CATEGORIES:
        cat = "other"
    eq_type = _clean_text(body.get("equipment_type"), 20).lower()
    if eq_type not in EQUIPMENT_TYPES:
        eq_type = ""
    from backend.ai.parts_ai_lookup import filter_product_photos, confirmed_identity
    known = confirmed_identity(part_number, name)
    if known:
        name, cat = known
    return {
        "part_number": part_number,
        "part_number_norm": normalize_part_number(part_number),
        "name": name,
        "manufacturer": _clean_text(body.get("manufacturer"), 80),
        "category": cat,
        "equipment_type": eq_type,
        "related_context": _clean_multiline(body.get("related_context"), 500),
        "estimated_price": _clean_text(body.get("estimated_price"), 60),
        "price_quotes": _clean_price_quotes(body.get("price_quotes")),
        "location": _clean_text(body.get("location"), 140),
        "oem_numbers": _clean_str_list(body.get("oem_numbers"), max_items=30, max_len=64),
        "compatibility": _clean_text(body.get("compatibility"), 400),
        "summary": _clean_multiline(body.get("summary"), 2400),
        "how_it_works": _clean_multiline(body.get("how_it_works"), 3000),
        "symptoms": _clean_str_list(body.get("symptoms"), max_items=15, max_len=240),
        "checks": _clean_str_list(body.get("checks"), max_items=15, max_len=260),
        "recommended_action": _clean_multiline(body.get("recommended_action"), 2000),
        "specs": _clean_specs(body.get("specs")),
        "photos": filter_product_photos(_clean_photos(body.get("photos")), part_number, name, _clean_text(body.get("manufacturer"), 80)),
        "sources": _clean_sources(body.get("sources")),
        "keywords": _clean_text(body.get("keywords"), 500),
    }


def _row_to_dict(row) -> dict:
    def _jload(raw, fallback):
        try:
            v = json.loads(raw or "")
            return v if isinstance(v, type(fallback)) else fallback
        except Exception:
            return fallback

    from backend.ai.parts_ai_lookup import filter_product_photos
    return {
        "id": row["id"],
        "part_number": row["part_number"],
        "name": row["name"],
        "manufacturer": row["manufacturer"],
        "category": row["category"],
        "equipment_type": row["equipment_type"] if "equipment_type" in row.keys() else "",
        "related_context": row["related_context"] if "related_context" in row.keys() else "",
        "estimated_price": row["estimated_price"] if "estimated_price" in row.keys() else "",
        "price_quotes": _jload(row["price_quotes_json"], []) if "price_quotes_json" in row.keys() else [],
        "location": row["location"],
        "oem_numbers": _jload(row["oem_numbers_json"], []),
        "compatibility": row["compatibility"],
        "summary": row["summary"],
        "how_it_works": row["how_it_works"],
        "symptoms": _jload(row["symptoms_json"], []),
        "checks": _jload(row["checks_json"], []),
        "recommended_action": row["recommended_action"],
        "specs": _jload(row["specs_json"], []),
        "photos": filter_product_photos(_jload(row["photos_json"], []), row["part_number"], row["name"], row["manufacturer"]),
        "sources": _jload(row["sources_json"], []),
        "keywords": row["keywords"],
        "created_by": row["created_by"],
        "created_by_name": row["created_by_name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _score_part(part: dict, query: str) -> float:
    q = query.strip().lower()
    if not q:
        return 1.0
    q_norm = normalize_part_number(q)
    score = 0.0

    pn_norm = normalize_part_number(part.get("part_number", ""))
    oem_norms = [normalize_part_number(x) for x in (part.get("oem_numbers") or []) if x]

    if q_norm and pn_norm:
        if q_norm == pn_norm:
            score += 140.0
        elif pn_norm.startswith(q_norm) or pn_norm.endswith(q_norm):
            score += 95.0
        elif len(q_norm) >= 3 and q_norm in pn_norm:
            score += 75.0
        elif len(pn_norm) >= 4 and pn_norm in q_norm:
            score += 70.0

    if q_norm and oem_norms:
        if any(q_norm == o for o in oem_norms):
            score += 125.0
        elif any(len(q_norm) >= 3 and (q_norm in o or o in q_norm) for o in oem_norms):
            score += 80.0

    name_l = (part.get("name") or "").lower()
    mfg_l = (part.get("manufacturer") or "").lower()
    loc_l = (part.get("location") or "").lower()
    eq_l = (part.get("equipment_type") or "").lower()
    rel_l = (part.get("related_context") or "").lower()
    compat_l = (part.get("compatibility") or "").lower()
    kw_l = (part.get("keywords") or "").lower()
    summary_l = (part.get("summary") or "").lower()
    symptoms_l = " ".join(part.get("symptoms") or []).lower()
    specs_l = " ".join(f"{s.get('label','')} {s.get('value','')}" for s in (part.get("specs") or [])).lower()

    if q in name_l:
        score += 70.0
    if q in mfg_l:
        score += 45.0
    if q in compat_l or q in kw_l or q in rel_l:
        score += 35.0
    if q in symptoms_l or q in summary_l or q in loc_l or q in specs_l or q in eq_l:
        score += 25.0

    hay = " ".join([
        part.get("part_number", ""),
        " ".join(part.get("oem_numbers") or []),
        name_l, mfg_l, loc_l, eq_l, rel_l, compat_l, kw_l, summary_l, symptoms_l, specs_l,
    ]).lower()
    hay_tokens = set(re.findall(r"[a-z0-9]{2,}", hay))
    q_tokens = [t for t in re.findall(r"[a-z0-9]{2,}", q) if t not in {"the", "for", "and", "part", "truck"}]

    if q_tokens:
        matched = 0
        for tok in q_tokens:
            if tok in hay:
                matched += 1
                score += 18.0
            elif len(tok) >= 4:
                # Typo tolerance (e.g. "altrenator" -> "alternator", "thermostatt" -> "thermostat")
                best_ratio = max((SequenceMatcher(None, tok, ht).ratio() for ht in hay_tokens if abs(len(ht) - len(tok)) <= 2), default=0.0)
                if best_ratio >= 0.78:
                    matched += 1
                    score += 12.0 * best_ratio
        if matched == len(q_tokens):
            score += 30.0
        elif matched == 0 and score == 0.0:
            return 0.0

    return score
