"""Persistent SQLite storage for Kurtex Team Schedule on the backend DATA_DIR volume."""
from __future__ import annotations

import math
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))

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
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
MAX_BLOCK_SPAN_DAYS = 90
VALID_PAY_MODES = frozenset({"hourly", "per_shift"})
MAX_PAY_RATE = 100000.0

_INIT_LOCK = threading.Lock()
_INIT_PATHS: set[str] = set()


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _db_path() -> str:
    explicit = os.getenv("KURTEX_TEAM_SCHEDULE_DB", "").strip()
    if explicit:
        return explicit
    env_dir = Path(os.getenv("DATA_DIR", "/app/data"))
    base = env_dir if env_dir != Path("/app/data") else DATA_DIR
    return str(base / "kurtex-team-schedule.sqlite3")


def parse_ymd(value: object) -> date | None:
    raw = str(value or "").strip()
    if not DATE_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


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


@contextmanager
def _db():
    path = _db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        with _INIT_LOCK:
            if path not in _INIT_PATHS:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ts_blocks ("
                    "id TEXT PRIMARY KEY, "
                    "user_id TEXT NOT NULL, "
                    "user_name TEXT NOT NULL, "
                    "title TEXT NOT NULL, "
                    "shift_kind TEXT NOT NULL DEFAULT 'day', "
                    "start_date TEXT NOT NULL, "
                    "end_date TEXT NOT NULL, "
                    "start_time TEXT NOT NULL DEFAULT '', "
                    "end_time TEXT NOT NULL DEFAULT '', "
                    "color TEXT NOT NULL DEFAULT 'sky', "
                    "note TEXT NOT NULL DEFAULT '', "
                    "created_by TEXT NOT NULL DEFAULT '', "
                    "created_at TEXT NOT NULL, "
                    "updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ts_member_colors ("
                    "user_id TEXT PRIMARY KEY, "
                    "user_name TEXT NOT NULL, "
                    "color TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ts_member_rates ("
                    "user_id TEXT PRIMARY KEY, "
                    "user_name TEXT NOT NULL DEFAULT '', "
                    "pay_mode TEXT NOT NULL DEFAULT 'hourly', "
                    "rate REAL NOT NULL DEFAULT 0, "
                    "night_rate REAL, "
                    "updated_by TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ts_blocks_dates "
                    "ON ts_blocks(start_date, end_date)"
                )
                conn.commit()
                _INIT_PATHS.add(path)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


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
        "INSERT OR REPLACE INTO ts_member_colors(user_id, user_name, color) VALUES(?, ?, ?)",
        (user_id, user_name, col),
    )
    return col


def get_member_colors() -> dict[str, str]:
    with _db() as conn:
        rows = conn.execute("SELECT user_id, color FROM ts_member_colors").fetchall()
        return {str(r["user_id"]): str(r["color"]) for r in rows if r["color"] in VALID_COLORS}


def resolve_member_color(user_id: str, user_name: str, preferred: str = "") -> str:
    with _db() as conn:
        return _upsert_member_color(conn, str(user_id), str(user_name), preferred)


def resolve_member_colors_batch(members: list[tuple[str, str]]) -> dict[str, str]:
    with _db() as conn:
        existing = {
            str(r["user_id"]): str(r["color"])
            for r in conn.execute("SELECT user_id, color FROM ts_member_colors").fetchall()
            if r["color"] in VALID_COLORS
        }
        out: dict[str, str] = {}
        for uid, name in members:
            suid = str(uid)
            col = existing.get(suid)
            if not col:
                col = _pick_color(suid or name)
                conn.execute(
                    "INSERT OR REPLACE INTO ts_member_colors(user_id, user_name, color) VALUES(?, ?, ?)",
                    (suid, str(name), col),
                )
                existing[suid] = col
            out[suid] = col
        return out


def list_blocks(range_start: str, range_end: str) -> list[dict]:
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM ts_blocks WHERE end_date>=? AND start_date<=? "
            "ORDER BY start_date ASC, user_name ASC, id ASC",
            (range_start, range_end),
        ).fetchall()
        return [dict(r) for r in rows]


def create_block(payload: dict, actor_name: str = "") -> dict:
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

    block_id = "ts_" + secrets.token_hex(8)
    iso = _utc_iso_now()
    with _db() as conn:
        color = _upsert_member_color(conn, member_id, member_name, preferred_color)
        conn.execute(
            "INSERT INTO ts_blocks(id, user_id, user_name, title, shift_kind, start_date, end_date, "
            "start_time, end_time, color, note, created_by, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                block_id,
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
                str(actor_name or "")[:80],
                iso,
                iso,
            ),
        )
        row = conn.execute("SELECT * FROM ts_blocks WHERE id=?", (block_id,)).fetchone()
        return dict(row)


def update_block(block_id: str, payload: dict) -> dict | None:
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
        row = conn.execute("SELECT * FROM ts_blocks WHERE id=?", (block_id,)).fetchone()
        return dict(row)


def delete_block(block_id: str) -> bool:
    with _db() as conn:
        cur = conn.execute("DELETE FROM ts_blocks WHERE id=?", (block_id,))
        return cur.rowcount > 0


def _parse_money(value: object, label: str, *, allow_none: bool = False) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if allow_none:
            return None
        raise ValueError(f"{label.capitalize()} is required.")
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}.")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {label}.") from exc
    if not math.isfinite(num) or num < 0 or num > MAX_PAY_RATE:
        raise ValueError(f"{label.capitalize()} must be between 0 and {int(MAX_PAY_RATE)}.")
    return round(num, 2)


def list_member_rates() -> dict[str, dict]:
    with _db() as conn:
        rows = conn.execute("SELECT * FROM ts_member_rates").fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            item = dict(r)
            uid = str(item["user_id"])
            item["rate"] = round(float(item.get("rate") or 0), 2)
            item["night_rate"] = round(float(item["night_rate"]), 2) if item.get("night_rate") is not None else None
            out[uid] = item
        return out


def upsert_member_rate(user_id: str, payload: dict, actor_name: str = "") -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Invalid pay rate payload.")
    clean_uid = str(user_id or "").strip()[:80]
    if not clean_uid:
        raise ValueError("Team member ID is required.")
    pay_mode = str(payload.get("pay_mode") or "hourly").strip().lower()
    if pay_mode not in VALID_PAY_MODES:
        raise ValueError("Pay mode must be 'hourly' or 'per_shift'.")
    rate = _parse_money(payload.get("rate"), "rate", allow_none=False)
    night_rate = _parse_money(payload.get("night_rate"), "night rate", allow_none=True)
    user_name = str(payload.get("user_name") or "").strip()[:80]
    iso = _utc_iso_now()
    with _db() as conn:
        conn.execute(
            "INSERT INTO ts_member_rates(user_id, user_name, pay_mode, rate, night_rate, updated_by, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "user_name=CASE WHEN excluded.user_name<>'' THEN excluded.user_name ELSE ts_member_rates.user_name END, "
            "pay_mode=excluded.pay_mode, rate=excluded.rate, night_rate=excluded.night_rate, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (clean_uid, user_name, pay_mode, rate, night_rate, str(actor_name or "")[:80], iso),
        )
        row = conn.execute("SELECT * FROM ts_member_rates WHERE user_id=?", (clean_uid,)).fetchone()
        out = dict(row)
        out["rate"] = round(float(out.get("rate") or 0), 2)
        out["night_rate"] = round(float(out["night_rate"]), 2) if out.get("night_rate") is not None else None
        return out


def delete_member_rate(user_id: str) -> bool:
    clean_uid = str(user_id or "").strip()[:80]
    if not clean_uid:
        return False
    with _db() as conn:
        cur = conn.execute("DELETE FROM ts_member_rates WHERE user_id=?", (clean_uid,))
        return cur.rowcount > 0
