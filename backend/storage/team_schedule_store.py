"""Persistent SQLite storage for Kurtex Team Schedule on the backend DATA_DIR volume."""
from __future__ import annotations

import re
import secrets
import sqlite3
from datetime import date, timedelta

from backend.storage.team_schedule_base import (  # noqa: F401
    DATA_DIR, _INIT_LOCK, _INIT_PATHS, _audit_order, _db, _db_path, _log_audit, _utc_iso_now, parse_ymd,
)
from backend.storage.team_payroll_store import (  # noqa: F401
    bulk_upsert_payouts, create_payroll_adjustment, delete_member_rate, delete_payroll_adjustment,
    get_payroll_settings, list_member_rates, list_payouts, list_payroll_adjustments, update_payroll_adjustment,
    update_payroll_settings, upsert_member_rate, upsert_payout,
)

VALID_SHIFT_KINDS = frozenset(
    {"morning", "day", "night", "holiday", "day_off", "sick", "meeting", "custom"}
)
VALID_COLORS = (
    "amber",
    "purple",
    "emerald",
    "sky",
    "taupe",
    "brown",
    "indigo",
    "crimson",
    "coral",
    "teal",
)
KIND_DEFAULT_SUFFIX = {
    "morning": "Morning",
    "day": "Day",
    "night": "Night",
    "holiday": "Holiday",
    "day_off": "Day Off",
    "sick": "Sick Leave",
    "meeting": "Meeting",
    "custom": "",
}
TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
MAX_BLOCK_SPAN_DAYS = 90
MAX_BULK_BLOCKS = 120


def _validate_time(value: object, label: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if not TIME_RE.match(raw):
        raise ValueError(f"Invalid {label} (expected HH:MM).")
    return raw


def _pick_color(seed: str) -> str:
    h = 0
    for idx, ch in enumerate(str(seed or "kurtex")):
        h = (h * 31 + ord(ch) * (idx + 1)) % len(VALID_COLORS)
    return VALID_COLORS[h]


def _slug_member_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:73]
    return "member:" + (slug or secrets.token_hex(4))


def _upsert_member_color(conn: sqlite3.Connection, user_id: str, user_name: str, preferred: str = "") -> str:
    pref = str(preferred or "").strip().lower()
    if pref in VALID_COLORS:
        conn.execute(
            "INSERT INTO ts_member_colors(user_id, user_name, color) VALUES(?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET user_name=excluded.user_name, color=excluded.color",
            (user_id, user_name, pref),
        )
        return pref
    row = conn.execute("SELECT color FROM ts_member_colors WHERE user_id=?", (user_id,)).fetchone()
    if row and row["color"] in VALID_COLORS:
        return str(row["color"])
    col = _pick_color(user_id or user_name)
    conn.execute(
        "INSERT INTO ts_member_colors(user_id, user_name, color) VALUES(?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET user_name=excluded.user_name, color=excluded.color",
        (user_id, user_name, col),
    )
    return col


def get_member_colors() -> dict[str, str]:
    with _db(write=False) as conn:
        rows = conn.execute("SELECT user_id, color FROM ts_member_colors").fetchall()
        return {str(r["user_id"]): str(r["color"]) for r in rows if r["color"] in VALID_COLORS}


def resolve_member_color(user_id: str, user_name: str, preferred: str = "") -> str:
    with _db() as conn:
        return _upsert_member_color(conn, str(user_id), str(user_name), preferred)


def resolve_member_colors_batch(members: list[tuple[str, str]]) -> dict[str, str]:
    """Saved colors, and for the others the color they will get when it is first saved."""
    saved = get_member_colors()
    return {str(uid): saved.get(str(uid)) or _pick_color(str(uid) or name) for uid, name in members}


def list_blocks(range_start: str, range_end: str) -> list[dict]:
    with _db(write=False) as conn:
        rows = conn.execute(
            "SELECT * FROM ts_blocks WHERE end_date>=? AND start_date<=? "
            "ORDER BY start_date ASC, user_name ASC, id ASC",
            (range_start, range_end),
        ).fetchall()
        return [dict(r) for r in rows]


def _validate_block_payload(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Invalid schedule block payload.")
    member_name = str(payload.get("user_name") or "").strip()[:80]
    if not member_name:
        raise ValueError("Team member name is required.")
    member_id = str(payload.get("user_id") or "").strip()[:80] or _slug_member_id(member_name)
    shift_kind = str(payload.get("shift_kind") or "day").strip().lower()
    if shift_kind not in VALID_SHIFT_KINDS:
        raise ValueError("Invalid shift or event type.")
    d1 = parse_ymd(payload.get("start_date"))
    d2 = parse_ymd(payload.get("end_date") if payload.get("end_date") is not None else payload.get("start_date"))
    if not d1 or not d2:
        raise ValueError("Provide valid start and end dates (YYYY-MM-DD).")
    if d2 < d1:
        raise ValueError("End date must be on or after start date.")
    if (d2 - d1).days + 1 > MAX_BLOCK_SPAN_DAYS:
        raise ValueError(f"Schedule block cannot exceed {MAX_BLOCK_SPAN_DAYS} consecutive days.")
    start_time = _validate_time(payload.get("start_time"), "start time")
    end_time = _validate_time(payload.get("end_time"), "end time")
    title = str(payload.get("title") or "").strip()[:90]
    if not title:
        suffix = KIND_DEFAULT_SUFFIX.get(shift_kind, "")
        title = f"{member_name} {suffix}".strip()
    note = str(payload.get("note") or "").strip()[:400]
    preferred_color = str(payload.get("color") or "").strip().lower()
    if preferred_color and preferred_color not in VALID_COLORS:
        raise ValueError("Invalid color choice.")
    return {
        "user_id": member_id,
        "user_name": member_name,
        "shift_kind": shift_kind,
        "start_date": d1.isoformat(),
        "end_date": d2.isoformat(),
        "start_time": start_time,
        "end_time": end_time,
        "title": title,
        "note": note,
        "preferred_color": preferred_color,
    }


def create_block(payload: dict, actor_name: str = "") -> dict:
    clean = _validate_block_payload(payload)
    block_id = "ts_" + secrets.token_hex(8)
    iso = _utc_iso_now()
    with _db() as conn:
        color = _upsert_member_color(conn, clean["user_id"], clean["user_name"], clean["preferred_color"])
        conn.execute(
            "INSERT INTO ts_blocks(id, user_id, user_name, title, shift_kind, start_date, end_date, "
            "start_time, end_time, color, note, created_by, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                block_id,
                clean["user_id"],
                clean["user_name"],
                clean["title"],
                clean["shift_kind"],
                clean["start_date"],
                clean["end_date"],
                clean["start_time"],
                clean["end_time"],
                color,
                clean["note"],
                str(actor_name or "")[:80],
                iso,
                iso,
            ),
        )
        span = clean["start_date"] if clean["start_date"] == clean["end_date"] else f"{clean['start_date']} to {clean['end_date']}"
        _log_audit(conn, "create", "block", block_id, f'Added "{clean["title"]}" ({span})', actor_name)
        row = conn.execute("SELECT * FROM ts_blocks WHERE id=?", (block_id,)).fetchone()
        return dict(row)


def create_blocks_bulk(blocks_payload: list[dict], actor_name: str = "", summary_label: str = "") -> list[dict]:
    if not isinstance(blocks_payload, list) or not blocks_payload:
        raise ValueError("Provide at least one schedule block.")
    if len(blocks_payload) > MAX_BULK_BLOCKS:
        raise ValueError(f"Cannot create more than {MAX_BULK_BLOCKS} blocks at once.")
    cleaned = [_validate_block_payload(item) for item in blocks_payload]
    iso = _utc_iso_now()
    created_ids: list[str] = []
    with _db() as conn:
        for clean in cleaned:
            block_id = "ts_" + secrets.token_hex(8)
            color = _upsert_member_color(conn, clean["user_id"], clean["user_name"], clean["preferred_color"])
            conn.execute(
                "INSERT INTO ts_blocks(id, user_id, user_name, title, shift_kind, start_date, end_date, "
                "start_time, end_time, color, note, created_by, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    block_id,
                    clean["user_id"],
                    clean["user_name"],
                    clean["title"],
                    clean["shift_kind"],
                    clean["start_date"],
                    clean["end_date"],
                    clean["start_time"],
                    clean["end_time"],
                    color,
                    clean["note"],
                    str(actor_name or "")[:80],
                    iso,
                    iso,
                ),
            )
            created_ids.append(block_id)
        label = str(summary_label or "").strip()[:180] or f"Created {len(created_ids)} schedule blocks"
        _log_audit(conn, "bulk_create", "block", created_ids[0], label, actor_name)
        placeholders = ",".join("?" for _ in created_ids)
        rows = conn.execute(f"SELECT * FROM ts_blocks WHERE id IN ({placeholders})", created_ids).fetchall()
        by_id = {str(r["id"]): dict(r) for r in rows}
        return [by_id[bid] for bid in created_ids if bid in by_id]


def update_block(block_id: str, payload: dict, actor_name: str = "") -> dict | None:
    if not isinstance(payload, dict):
        raise ValueError("Invalid schedule block payload.")
    with _db() as conn:
        existing = conn.execute("SELECT * FROM ts_blocks WHERE id=?", (block_id,)).fetchone()
        if not existing:
            return None
        member_name = (
            str(payload.get("user_name")).strip()[:80]
            if "user_name" in payload and payload.get("user_name") is not None
            else str(existing["user_name"])
        )
        if not member_name:
            raise ValueError("Team member name is required.")
        if "user_id" in payload and payload.get("user_id") is not None and str(payload.get("user_id")).strip():
            member_id = str(payload.get("user_id")).strip()[:80]
        elif member_name != existing["user_name"]:
            member_id = _slug_member_id(member_name)
        else:
            member_id = str(existing["user_id"])

        shift_kind = (
            str(payload.get("shift_kind") or "").strip().lower()
            if "shift_kind" in payload
            else str(existing["shift_kind"])
        )
        if shift_kind not in VALID_SHIFT_KINDS:
            raise ValueError("Invalid shift or event type.")

        d1 = parse_ymd(payload.get("start_date") if "start_date" in payload else existing["start_date"])
        d2 = parse_ymd(payload.get("end_date") if "end_date" in payload else existing["end_date"])
        if not d1 or not d2:
            raise ValueError("Provide valid start and end dates (YYYY-MM-DD).")
        if d2 < d1:
            raise ValueError("End date must be on or after start date.")
        if (d2 - d1).days + 1 > MAX_BLOCK_SPAN_DAYS:
            raise ValueError(f"Schedule block cannot exceed {MAX_BLOCK_SPAN_DAYS} consecutive days.")

        start_time = _validate_time(
            payload.get("start_time") if "start_time" in payload else existing["start_time"],
            "start time",
        )
        end_time = _validate_time(
            payload.get("end_time") if "end_time" in payload else existing["end_time"],
            "end time",
        )
        title = (
            str(payload.get("title") or "").strip()[:90]
            if "title" in payload
            else str(existing["title"])
        )
        if not title:
            suffix = KIND_DEFAULT_SUFFIX.get(shift_kind, "")
            title = f"{member_name} {suffix}".strip()
        note = (
            str(payload.get("note") or "").strip()[:400]
            if "note" in payload
            else str(existing["note"])
        )
        preferred_color = (
            str(payload.get("color") or "").strip().lower()
            if "color" in payload
            else str(existing["color"])
        )
        if preferred_color and preferred_color not in VALID_COLORS:
            raise ValueError("Invalid color choice.")
        color = _upsert_member_color(conn, member_id, member_name, preferred_color or str(existing["color"]))

        conn.execute(
            "UPDATE ts_blocks SET user_id=?, user_name=?, title=?, shift_kind=?, start_date=?, end_date=?, "
            "start_time=?, end_time=?, color=?, note=?, updated_at=? WHERE id=?",
            (
                member_id,
                member_name,
                title,
                shift_kind,
                d1.isoformat(),
                d2.isoformat(),
                start_time,
                end_time,
                color,
                note,
                _utc_iso_now(),
                block_id,
            ),
        )
        span = d1.isoformat() if d1 == d2 else f"{d1.isoformat()} to {d2.isoformat()}"
        _log_audit(conn, "update", "block", block_id, f'Updated "{title}" ({span})', actor_name)
        row = conn.execute("SELECT * FROM ts_blocks WHERE id=?", (block_id,)).fetchone()
        return dict(row)


def delete_block(block_id: str, actor_name: str = "") -> bool:
    with _db() as conn:
        existing = conn.execute("SELECT title, start_date, end_date FROM ts_blocks WHERE id=?", (block_id,)).fetchone()
        if not existing:
            return False
        cur = conn.execute("DELETE FROM ts_blocks WHERE id=?", (block_id,))
        if cur.rowcount > 0:
            span = existing["start_date"] if existing["start_date"] == existing["end_date"] else f"{existing['start_date']} to {existing['end_date']}"
            _log_audit(conn, "delete", "block", block_id, f'Deleted "{existing["title"]}" ({span})', actor_name)
            return True
        return False


def year_day_counts(
    year: int,
    *,
    exclude_user_ids: set[str] | None = None,
    exclude_names_lower: set[str] | None = None,
    known_user_ids: set[str] | None = None,
) -> dict[str, int]:
    if not isinstance(year, int) or year < 1970 or year > 2100:
        raise ValueError("Invalid year (expected 1970–2100).")
    yr_start = date(year, 1, 1)
    yr_end = date(year, 12, 31)
    ex_ids = exclude_user_ids or set()
    ex_names = exclude_names_lower or set()
    known_ids = known_user_ids or set()
    counts: dict[str, int] = {}
    with _db(write=False) as conn:
        rows = conn.execute(
            "SELECT user_id, user_name, start_date, end_date FROM ts_blocks WHERE end_date>=? AND start_date<=?",
            (yr_start.isoformat(), yr_end.isoformat()),
        ).fetchall()
    for r in rows:
        uid = str(r["user_id"] or "")
        uname = str(r["user_name"] or "").strip().lower()
        if uid in ex_ids or (uid not in known_ids and uname and uname in ex_names):
            continue
        d1 = parse_ymd(r["start_date"])
        d2 = parse_ymd(r["end_date"])
        if not d1 or not d2:
            continue
        cur = max(d1, yr_start)
        end = min(d2, yr_end)
        while cur <= end:
            key = cur.isoformat()
            counts[key] = counts.get(key, 0) + 1
            cur += timedelta(days=1)
    return counts


def list_audit_log(limit: int = 60) -> list[dict]:
    safe_limit = max(1, min(int(limit or 60), 200))
    with _db(write=False) as conn:
        rows = conn.execute(
            "SELECT id, action, entity_type, entity_id, summary, actor_name, created_at "
            f"FROM ts_audit_log ORDER BY created_at DESC, {_audit_order()} DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
        return [dict(r) for r in rows]


