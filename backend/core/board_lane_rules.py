"""Shared lane identifier and metadata validation."""
import re

BUILTIN_STAGES = ("jbs_plant", "meijer", "dealer_shop", "monitoring", "to_yard", "at_yard", "test")

def _sanitize_custom_lanes(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out = []
    seen = set(BUILTIN_STAGES)
    for item in raw:
        if not isinstance(item, dict):
            continue
        lid = re.sub(r"[^a-z0-9_]", "_", str(item.get("id") or "").strip().lower()).strip("_")[:40]
        name = " ".join(str(item.get("name") or "").split()).strip()[:40]
        if not lid or not name or lid in seen:
            continue
        seen.add(lid)
        color = str(item.get("color") or "#7c3aed").strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            color = "#7c3aed"
        out.append({
            "id": lid,
            "name": name,
            "color": color,
            "created_by": str(item.get("created_by") or "")[:64],
            "created_at": str(item.get("created_at") or "")[:40],
        })
        if len(out) >= 25:
            break
    return out
