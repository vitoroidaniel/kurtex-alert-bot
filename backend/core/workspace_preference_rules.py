"""Shared Live Board preference validation; no storage dependencies."""
from __future__ import annotations

_WORKSPACE_BOARD_BOOL_DEFAULTS = {
    "background_alerts": True,
    "alert_sound": True,
    "ai_autocomplete": True,
    "ai_tab_badge": True,
    "hide_off_shift": True,
    "compact": False,
    "focus_mode": False,
}
_WORKSPACE_BOARD_BOOL_FIELDS = tuple(_WORKSPACE_BOARD_BOOL_DEFAULTS.keys())

_WORKSPACE_TOOLBAR_KEYS = (
    "priorities",
    "presets",
    "agent_filter",
    "my_cases",
    "watchlist",
    "has_shop",
    "unassigned",
    "off_shift",
    "zoom",
    "export_csv",
    "shift_summary",
    "compact",
    "refresh",
)

WORKSPACE_ZOOM_MIN = 70
WORKSPACE_ZOOM_MAX = 130
WORKSPACE_ZOOM_DEFAULT = 100


def _sanitize_board_zoom(raw) -> int:
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        return WORKSPACE_ZOOM_DEFAULT
    if val < WORKSPACE_ZOOM_MIN:
        return WORKSPACE_ZOOM_MIN
    if val > WORKSPACE_ZOOM_MAX:
        return WORKSPACE_ZOOM_MAX
    return val


def _sanitize_key_list(raw, *, allow_colon: bool = True, max_items: int = 80, max_len: int = 64) -> list[str]:
    """Return bounded deduplicated list of safe identifier keys."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    allowed_extra = {"-", "_", ":"} if allow_colon else {"-", "_"}
    for item in raw:
        key = "".join(ch for ch in str(item or "").strip()[:max_len] if ch.isalnum() or ch in allowed_extra)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= max_items:
            break
    return out


def _sanitize_saved_view_conditions(raw_conds) -> list[dict]:
    if not isinstance(raw_conds, list):
        return []
    out = []
    for item in raw_conds[:20]:
        if not isinstance(item, dict):
            continue
        field = str(item.get("field") or "").strip()[:48]
        op = str(item.get("operator") or "contains").strip()[:48]
        if not field:
            continue
        val = str(item.get("value") or "")[:240]
        raw_vals = item.get("values")
        vals = [str(v)[:120] for v in raw_vals[:40] if v is not None] if isinstance(raw_vals, list) else []
        out.append({
            "field": field,
            "operator": op,
            "value": val,
            "values": vals,
        })
    return out


def _sanitize_saved_view_filters(raw_filters) -> dict:
    f = raw_filters if isinstance(raw_filters, dict) else {}
    prio = str(f.get("priority") or "all").strip().lower()
    if prio not in ("all", "high", "medium", "low", "gray"):
        prio = "all"
    view_mode = str(f.get("view") or "board").strip().lower()
    if view_mode not in ("board", "grid", "table"):
        view_mode = "board"
    vtype = str(f.get("vehicle_type") or "all").strip().lower()
    if vtype not in ("all", "truck", "trailer", "reefer"):
        vtype = "all"
    match_mode = "any" if str(f.get("match_mode") or "all").strip().lower() == "any" else "all"
    return {
        "priority": prio,
        "agent": str(f.get("agent") or "all").strip()[:64] or "all",
        "my_cases": bool(f.get("my_cases", False)),
        "watchlist_only": bool(f.get("watchlist_only", False)),
        "unread_only": bool(f.get("unread_only", False)),
        "has_shop": bool(f.get("has_shop", False)),
        "unassigned": bool(f.get("unassigned", False)),
        "vehicle_type": vtype,
        "hide_off_shift": bool(f.get("hide_off_shift", True)),
        "query": str(f.get("query") or "")[:160],
        "view": view_mode,
        "compact": bool(f.get("compact", False)),
        "match_mode": match_mode,
        "shared": bool(f.get("shared", False)),
        "include_parent_rows": bool(f.get("include_parent_rows", False)),
        "conditions": _sanitize_saved_view_conditions(f.get("conditions")),
    }


def _sanitize_workspace_board_prefs(raw) -> dict:
    src = raw if isinstance(raw, dict) else {}
    prefs = {
        key: bool(src.get(key, default_val))
        for key, default_val in _WORKSPACE_BOARD_BOOL_DEFAULTS.items()
    }
    raw_view = str(src.get("board_view") or "board").strip().lower()
    prefs["board_view"] = "grid" if raw_view in ("grid", "table") else "board"
    prefs["board_zoom"] = _sanitize_board_zoom(src.get("board_zoom", WORKSPACE_ZOOM_DEFAULT))
    collapsed_lanes = _sanitize_key_list(src.get("collapsed_lanes"), allow_colon=True, max_items=80, max_len=64)
    collapsed_set = set(collapsed_lanes)
    expanded_lanes = [
        k for k in _sanitize_key_list(src.get("expanded_lanes"), allow_colon=True, max_items=80, max_len=64)
        if k not in collapsed_set
    ]
    prefs["collapsed_lanes"] = collapsed_lanes
    prefs["expanded_lanes"] = expanded_lanes
    prefs["lane_order"] = _sanitize_key_list(src.get("lane_order"), allow_colon=True, max_items=120, max_len=64)
    prefs["watchlist_ids"] = _sanitize_key_list(src.get("watchlist_ids"), allow_colon=True, max_items=200, max_len=48)
    raw_tb = src.get("toolbar_visibility")
    tb = raw_tb if isinstance(raw_tb, dict) else {}
    prefs["toolbar_visibility"] = {
        key: bool(tb.get(key, True))
        for key in _WORKSPACE_TOOLBAR_KEYS
    }
    views = []
    seen_ids = set()
    raw_views = src.get("saved_views")
    if isinstance(raw_views, list):
        for item in raw_views:
            entry = _sanitize_saved_view_item(item)
            if not entry or entry["id"] in seen_ids:
                continue
            seen_ids.add(entry["id"])
            entry.pop("owner_id", None)
            entry.pop("owner_name", None)
            views.append(entry)
            if len(views) >= 20:
                break
    prefs["saved_views"] = views
    prefs["active_view_id"] = str(src.get("active_view_id") or "").strip()[:64]
    return prefs


def _sanitize_saved_view_item(item, *, owner_id: str = "", owner_name: str = ""):
    if not isinstance(item, dict):
        return None
    vid = "".join(ch for ch in str(item.get("id") or "").strip()[:48] if ch.isalnum() or ch in ("-", "_"))
    name = " ".join(str(item.get("name") or "").split()).strip()[:48]
    if not vid or not name:
        return None
    entry = {
        "id": vid,
        "name": name,
        "filters": _sanitize_saved_view_filters(item.get("filters")),
        "pin_to_toolbar": bool(item.get("pin_to_toolbar", False)),
    }
    created_at = str(item.get("created_at") or "").strip()[:40]
    if created_at:
        entry["created_at"] = created_at
    oid = str(owner_id or item.get("owner_id") or "").strip()[:48]
    oname = " ".join(str(owner_name or item.get("owner_name") or "").split()).strip()[:64]
    if oid:
        entry["owner_id"] = oid
    if oname:
        entry["owner_name"] = oname
    return entry


