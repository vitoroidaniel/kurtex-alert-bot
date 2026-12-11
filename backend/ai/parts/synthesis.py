"""Legacy response parsing and descriptive fallback."""
from __future__ import annotations
import json
import re
from .identity import _guess_category,normalize_part_number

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
