"""SQLite-backed per-user frontend preferences on DATA_DIR volume."""

from __future__ import annotations

import json
import os
from pathlib import Path

from backend.core.app_time import utc_now
from backend.storage import db

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
PREFERENCES_FILE = DATA_DIR / "frontend_preferences.json"


def _storage_dir() -> Path:
    env_dir = Path(os.getenv("DATA_DIR", "/app/data"))
    if env_dir != DATA_DIR:
        env_dir.mkdir(parents=True, exist_ok=True)
        return env_dir
    return DATA_DIR


def _read_user_prefs(user_id, data_dir: Path | None = None) -> dict:
    with db.read_conn(data_dir or _storage_dir()) as conn:
        row = conn.execute(
            "SELECT data_json FROM preferences WHERE user_id=?",
            (str(user_id),),
        ).fetchone()
    if not row:
        return {}
    try:
        data = json.loads(row["data_json"])
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _mutate_user_prefs(user_id, mutator, data_dir: Path | None = None):
    """Run an atomic read-modify-write transform on a user's preferences JSON."""
    now = utc_now().isoformat()
    uid = str(user_id)
    with db.write_tx(data_dir or _storage_dir()) as conn:
        row = conn.execute(
            "SELECT data_json FROM preferences WHERE user_id=?",
            (uid,),
        ).fetchone()
        data = {}
        if row:
            try:
                parsed = json.loads(row["data_json"])
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
        result = mutator(data)
        conn.execute(
            """INSERT INTO preferences(user_id, data_json, updated_at) VALUES(?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET data_json=excluded.data_json, updated_at=excluded.updated_at""",
            (uid, json.dumps(data, ensure_ascii=False, separators=(",", ":")), now),
        )
        return result


def _update_user_section(user_id, section: str, value, data_dir: Path | None = None) -> None:
    def _apply(data):
        if section == "interface":
            existing = data.get("interface")
            merged = dict(existing) if isinstance(existing, dict) else {}
            merged.update(value)
            data["interface"] = merged
        else:
            data[section] = value
    _mutate_user_prefs(user_id, _apply, data_dir=data_dir)


def get_overview(user_id):
    value = _read_user_prefs(user_id).get("overview", {})
    return value if isinstance(value, dict) else {}


def save_overview(user_id, value):
    _update_user_section(user_id, "overview", value)
    return value


def get_home_grid(user_id):
    value = _read_user_prefs(user_id).get("home_grid", {})
    return value if isinstance(value, dict) else {}


def save_home_grid(user_id, value):
    _update_user_section(user_id, "home_grid", value)
    return value


def get_home_notes(user_id):
    result = _read_user_prefs(user_id).get("home_notes", [])
    return result if isinstance(result, list) else []


def save_home_notes(user_id, value):
    _update_user_section(user_id, "home_notes", value)
    return value


def get_interface(user_id):
    """Return the account's interface/notification settings, or an empty record."""
    value = _read_user_prefs(user_id).get("interface", {})
    return dict(value) if isinstance(value, dict) else {}


def save_interface(user_id, value):
    """Update only interface settings; never erase saved layout, notes or widgets."""
    _update_user_section(user_id, "interface", value)
    return get_interface(user_id)


def get_quick_replies(user_id, data_dir: Path | None = None):
    """Return custom user quick replies list or None if using defaults."""
    value = _read_user_prefs(user_id, data_dir=data_dir).get("quick_replies")
    return value if isinstance(value, list) else None


def save_quick_replies(user_id, value, data_dir: Path | None = None):
    """Persist custom user quick replies list (or None to reset to defaults)."""
    _update_user_section(user_id, "quick_replies", value, data_dir=data_dir)
    return get_quick_replies(user_id, data_dir=data_dir)


def get_case_reads(user_id, data_dir: Path | None = None) -> dict[str, str]:
    """Return map of case_id -> ISO timestamp when user last read case comments."""
    value = _read_user_prefs(user_id, data_dir=data_dir).get("case_reads", {})
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items() if k and isinstance(v, str)}


def save_case_reads(user_id, updates: dict[str, str], data_dir: Path | None = None) -> dict[str, str]:
    """Atomically merge monotonic read timestamps for a user and return updated map."""
    def _apply(data):
        existing = data.get("case_reads")
        merged = {
            str(k): str(v)
            for k, v in (existing.items() if isinstance(existing, dict) else ())
            if k and isinstance(v, str)
        }
        for cid, ts in (updates or {}).items():
            key = str(cid or "").strip()
            val = str(ts or "").strip()
            if not key or not val:
                continue
            prev = merged.get(key, "")
            if not prev or val > prev:
                merged[key] = val
        if len(merged) > 600:
            merged = dict(sorted(merged.items(), key=lambda kv: kv[1], reverse=True)[:600])
        data["case_reads"] = merged
        return merged

    return _mutate_user_prefs(user_id, _apply, data_dir=data_dir)


from backend.core.workspace_preference_rules import (
    _WORKSPACE_BOARD_BOOL_DEFAULTS,
    _WORKSPACE_BOARD_BOOL_FIELDS,
    _WORKSPACE_TOOLBAR_KEYS,
    WORKSPACE_ZOOM_MIN,
    WORKSPACE_ZOOM_MAX,
    WORKSPACE_ZOOM_DEFAULT,
    _sanitize_board_zoom,
    _sanitize_key_list,
    _sanitize_saved_view_conditions,
    _sanitize_saved_view_filters,
    _sanitize_workspace_board_prefs,
    _sanitize_saved_view_item
)

SHARED_VIEWS_KEY = "workspace_shared_views"


def _read_shared_views_from_conn(conn) -> list[dict]:
    row = conn.execute("SELECT data_json FROM kv_state WHERE key=?", (SHARED_VIEWS_KEY,)).fetchone()
    if not row:
        return []
    try:
        raw = json.loads(row["data_json"])
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for item in raw:
        clean = _sanitize_saved_view_item(item)
        if not clean or clean["id"] in seen or not clean["filters"].get("shared"):
            continue
        seen.add(clean["id"])
        out.append(clean)
        if len(out) >= 40:
            break
    return out


def get_shared_workspace_views(data_dir: Path | None = None) -> list[dict]:
    """Return team-shared saved filters across all workspace members."""
    with db.read_conn(data_dir or _storage_dir()) as conn:
        return _read_shared_views_from_conn(conn)


def _sync_user_shared_views(conn, user_id, owner_name: str, saved_views: list[dict]) -> list[dict]:
    uid = str(user_id)
    row = conn.execute("SELECT version, data_json FROM kv_state WHERE key=?", (SHARED_VIEWS_KEY,)).fetchone()
    ver = int(row["version"]) if row else 0
    existing = _read_shared_views_from_conn(conn) if row else []
    others = [v for v in existing if str(v.get("owner_id") or "") != uid]
    mine_shared = []
    for item in saved_views:
        clean = _sanitize_saved_view_item(item, owner_id=uid, owner_name=owner_name)
        if clean and clean["filters"].get("shared"):
            mine_shared.append(clean)
    merged = []
    seen = set()
    for item in [*mine_shared, *others]:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        merged.append(item)
        if len(merged) >= 40:
            break
    conn.execute(
        "INSERT INTO kv_state(key,version,data_json) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET version=excluded.version,data_json=excluded.data_json",
        (SHARED_VIEWS_KEY, ver + 1, json.dumps(merged, ensure_ascii=False, separators=(",", ":"))),
    )
    return merged


def get_workspace_board_prefs(user_id, data_dir: Path | None = None) -> dict:
    """Return validated Live Board workspace settings, toolbar layout, saved views, and shared team views."""
    raw = _read_user_prefs(user_id, data_dir=data_dir).get("workspace_board")
    prefs = _sanitize_workspace_board_prefs(raw)
    prefs["shared_views"] = get_shared_workspace_views(data_dir=data_dir)
    return prefs


def save_workspace_board_prefs(user_id, payload: dict, data_dir: Path | None = None, *, owner_name: str = "") -> dict:
    """Atomically merge/update validated Live Board workspace settings and return stored copy."""
    updates = payload if isinstance(payload, dict) else {}

    def _apply(data):
        if updates.get("reset") is True:
            clean = _sanitize_workspace_board_prefs({})
            data["workspace_board"] = clean
            return clean
        merged = _sanitize_workspace_board_prefs(data.get("workspace_board"))
        for key in _WORKSPACE_BOARD_BOOL_FIELDS:
            if key in updates:
                merged[key] = bool(updates[key])
        if "board_view" in updates:
            merged["board_view"] = str(updates.get("board_view") or "board").strip().lower()
        if "board_zoom" in updates:
            merged["board_zoom"] = _sanitize_board_zoom(updates.get("board_zoom"))
        if "collapsed_lanes" in updates:
            merged["collapsed_lanes"] = updates.get("collapsed_lanes")
        if "expanded_lanes" in updates:
            merged["expanded_lanes"] = updates.get("expanded_lanes")
        if "lane_order" in updates:
            merged["lane_order"] = updates.get("lane_order")
        if "watchlist_ids" in updates:
            merged["watchlist_ids"] = updates.get("watchlist_ids")
        if isinstance(updates.get("toolbar_visibility"), dict):
            tb_patch = updates["toolbar_visibility"]
            for tk in _WORKSPACE_TOOLBAR_KEYS:
                if tk in tb_patch:
                    merged["toolbar_visibility"][tk] = bool(tb_patch[tk])
        if "saved_views" in updates:
            merged["saved_views"] = _sanitize_workspace_board_prefs({"saved_views": updates["saved_views"]})["saved_views"]
        if "active_view_id" in updates:
            merged["active_view_id"] = str(updates.get("active_view_id") or "").strip()[:64]
        clean = _sanitize_workspace_board_prefs(merged)
        data["workspace_board"] = clean
        return clean

    saved = _mutate_user_prefs(user_id, _apply, data_dir=data_dir)
    if "saved_views" in updates or updates.get("reset") is True:
        with db.write_tx(data_dir or _storage_dir()) as conn:
            saved["shared_views"] = _sync_user_shared_views(
                conn,
                user_id,
                owner_name,
                saved.get("saved_views") or [],
            )
    else:
        saved["shared_views"] = get_shared_workspace_views(data_dir=data_dir)
    return saved


def manage_shared_workspace_view(
    view_id: str,
    *,
    actor_id: str,
    is_manager: bool = False,
    delete: bool = False,
    updates: dict | None = None,
    data_dir: Path | None = None,
) -> tuple[str, list[dict]]:
    """Update or delete a team-shared filter by ID when authorized (owner or manager/developer)."""
    vid = "".join(ch for ch in str(view_id or "").strip()[:48] if ch.isalnum() or ch in ("-", "_"))
    if not vid:
        return "not_found", []
    storage = data_dir or _storage_dir()
    now = utc_now().isoformat()
    uid = str(actor_id)
    target_owner_id = ""
    updated_owner_copy = None

    with db.write_tx(storage) as conn:
        row = conn.execute("SELECT version, data_json FROM kv_state WHERE key=?", (SHARED_VIEWS_KEY,)).fetchone()
        ver = int(row["version"]) if row else 0
        existing = _read_shared_views_from_conn(conn) if row else []
        target = next((v for v in existing if v.get("id") == vid), None)
        if not target:
            return "not_found", existing
        target_owner_id = str(target.get("owner_id") or "")
        if target_owner_id != uid and not is_manager:
            return "forbidden", existing

        if delete:
            next_list = [v for v in existing if v.get("id") != vid]
        else:
            patch = updates if isinstance(updates, dict) else {}
            candidate = {
                **target,
                **({"name": patch["name"]} if "name" in patch else {}),
                **({"filters": patch["filters"]} if "filters" in patch else {}),
                **({"pin_to_toolbar": patch["pin_to_toolbar"]} if "pin_to_toolbar" in patch else {}),
            }
            clean = _sanitize_saved_view_item(
                candidate,
                owner_id=target_owner_id,
                owner_name=str(target.get("owner_name") or ""),
            )
            if not clean:
                return "invalid", existing
            updated_owner_copy = clean
            if clean["filters"].get("shared"):
                next_list = [clean if v.get("id") == vid else v for v in existing]
            else:
                next_list = [v for v in existing if v.get("id") != vid]

        conn.execute(
            "INSERT INTO kv_state(key,version,data_json) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET version=excluded.version,data_json=excluded.data_json",
            (SHARED_VIEWS_KEY, ver + 1, json.dumps(next_list, ensure_ascii=False, separators=(",", ":"))),
        )

        # Keep the original creator's personal saved_views aligned when a manager updates/removes it.
        if target_owner_id:
            pref_row = conn.execute(
                "SELECT data_json FROM preferences WHERE user_id=?",
                (target_owner_id,),
            ).fetchone()
            if pref_row:
                try:
                    pdata = json.loads(pref_row["data_json"])
                except Exception:
                    pdata = {}
                if isinstance(pdata, dict) and isinstance(pdata.get("workspace_board"), dict):
                    wb = pdata["workspace_board"]
                    sv = wb.get("saved_views")
                    if isinstance(sv, list):
                        if delete:
                            wb["saved_views"] = [x for x in sv if not (isinstance(x, dict) and x.get("id") == vid)]
                            if wb.get("active_view_id") == vid:
                                wb["active_view_id"] = ""
                        elif updated_owner_copy is not None:
                            owner_clean = {k: v for k, v in updated_owner_copy.items() if k not in ("owner_id", "owner_name")}
                            wb["saved_views"] = [
                                owner_clean if (isinstance(x, dict) and x.get("id") == vid) else x
                                for x in sv
                            ]
                        conn.execute(
                            "UPDATE preferences SET data_json=?, updated_at=? WHERE user_id=?",
                            (json.dumps(pdata, ensure_ascii=False, separators=(",", ":")), now, target_owner_id),
                        )

    return "ok", next_list
