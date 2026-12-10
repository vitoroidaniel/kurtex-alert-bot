"""Shared quick-reply input validation, independent of persistence."""
import re

_ALLOWED_QUICK_REPLY_ICONS = {
    "ph-phone-outgoing", "ph-wrench", "ph-package", "ph-receipt", "ph-check-circle",
    "ph-road-horizon", "ph-map-pin", "ph-truck", "ph-shield-check", "ph-chat-dots",
    "ph-lightning", "ph-clock", "ph-warning", "ph-note", "ph-currency-dollar",
    "ph-snowflake", "ph-thermometer",
}

def normalize_quick_replies(items) -> list[dict]:
    if not isinstance(items, list) or len(items) > 40:
        raise ValueError("Quick replies must be a list of up to 40 templates.")
    cleaned = []
    seen_slashes = set()
    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise ValueError("Invalid quick reply entry.")
        label = re.sub(r"\s+", " ", str(raw.get("label") or "").strip())[:48]
        text_body = str(raw.get("text") or "").strip()[:600]
        if not label or not text_body:
            raise ValueError("Each quick reply needs a title and message.")
        raw_slash = str(raw.get("slash") or raw.get("command") or label).lstrip("/").strip().lower()
        slash = re.sub(r"[^a-z0-9_-]+", "", raw_slash)[:24] or f"reply{idx + 1}"
        base_slash = slash
        suffix = 2
        while slash in seen_slashes:
            slash = f"{base_slash[:20]}{suffix}"
            suffix += 1
        seen_slashes.add(slash)
        icon = str(raw.get("icon") or "ph-lightning").strip()
        if icon not in _ALLOWED_QUICK_REPLY_ICONS:
            icon = "ph-lightning"
        raw_id = re.sub(r"[^a-zA-Z0-9_-]+", "", str(raw.get("id") or ""))[:40]
        cleaned.append({
            "id": raw_id or f"qr-{slash}",
            "slash": slash,
            "label": label,
            "icon": icon,
            "text": text_body,
            "custom": bool(raw.get("custom", True)),
        })
    return cleaned

