"""Persistent SQLite storage for Kurtex Team Schedule on the backend DATA_DIR volume."""
from __future__ import annotations

import math
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from backend.storage.db import chosen_database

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
VALID_ADJUSTMENT_KINDS = frozenset({"bonus", "deduction"})
VALID_PAYOUT_STATUSES = frozenset({"pending", "approved", "paid"})
PERIOD_KEY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$")
MAX_PAY_RATE = 100000.0
MAX_BULK_BLOCKS = 120
MAX_BULK_PAYOUTS = 200
MAX_AUDIT_ROWS = 500
DEFAULT_PAYROLL_SETTINGS = {
    "break_minutes": 0,
    "break_min_hours": 6.0,
    "overtime_enabled": False,
    "overtime_weekly_hours": 40.0,
    "overtime_multiplier": 1.5,
    "holiday_multiplier": 1.0,
    "paid_vacation": False,
    "paid_sick": False,
    "paid_leave_hours": 8.0,
    "updated_by": "",
    "updated_at": "",
}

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
def _db(write: bool = True):
    database = chosen_database()
    if database:
        with database.write_tx() if write else database.read_conn() as conn:
            yield conn
        return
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
                    "CREATE TABLE IF NOT EXISTS ts_payroll_settings ("
                    "id TEXT PRIMARY KEY, "
                    "break_minutes INTEGER NOT NULL DEFAULT 0, "
                    "break_min_hours REAL NOT NULL DEFAULT 6.0, "
                    "overtime_enabled INTEGER NOT NULL DEFAULT 0, "
                    "overtime_weekly_hours REAL NOT NULL DEFAULT 40.0, "
                    "overtime_multiplier REAL NOT NULL DEFAULT 1.5, "
                    "holiday_multiplier REAL NOT NULL DEFAULT 1.0, "
                    "paid_vacation INTEGER NOT NULL DEFAULT 0, "
                    "paid_sick INTEGER NOT NULL DEFAULT 0, "
                    "paid_leave_hours REAL NOT NULL DEFAULT 8.0, "
                    "updated_by TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ts_payroll_adjustments ("
                    "id TEXT PRIMARY KEY, "
                    "user_id TEXT NOT NULL, "
                    "user_name TEXT NOT NULL DEFAULT '', "
                    "effective_date TEXT NOT NULL, "
                    "kind TEXT NOT NULL DEFAULT 'bonus', "
                    "amount REAL NOT NULL, "
                    "reason TEXT NOT NULL DEFAULT '', "
                    "created_by TEXT NOT NULL DEFAULT '', "
                    "created_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ts_adj_date "
                    "ON ts_payroll_adjustments(effective_date)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ts_payroll_payouts ("
                    "period_key TEXT NOT NULL, "
                    "user_id TEXT NOT NULL, "
                    "user_name TEXT NOT NULL DEFAULT '', "
                    "status TEXT NOT NULL DEFAULT 'pending', "
                    "note TEXT NOT NULL DEFAULT '', "
                    "paid_at TEXT NOT NULL DEFAULT '', "
                    "updated_by TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL, "
                    "PRIMARY KEY (period_key, user_id))"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ts_payouts_period "
                    "ON ts_payroll_payouts(period_key)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ts_audit_log ("
                    "id TEXT PRIMARY KEY, "
                    "action TEXT NOT NULL, "
                    "entity_type TEXT NOT NULL, "
                    "entity_id TEXT NOT NULL DEFAULT '', "
                    "summary TEXT NOT NULL, "
                    "actor_name TEXT NOT NULL DEFAULT '', "
                    "created_at TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ts_audit_created "
                    "ON ts_audit_log(created_at DESC)"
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


def _audit_order() -> str:
    """The column that keeps entries of the same second in order."""
    return "audit_order" if chosen_database() else "rowid"


def _log_audit(
    conn: sqlite3.Connection,
    action: str,
    entity_type: str,
    entity_id: str,
    summary: str,
    actor_name: str = "",
) -> None:
    conn.execute(
        "INSERT INTO ts_audit_log(id, action, entity_type, entity_id, summary, actor_name, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (
            "aud_" + secrets.token_hex(8),
            str(action)[:40],
            str(entity_type)[:30],
            str(entity_id or "")[:80],
            str(summary or "")[:240],
            str(actor_name or "")[:80],
            _utc_iso_now(),
        ),
    )
    order = _audit_order()
    conn.execute(
        f"DELETE FROM ts_audit_log WHERE {order} NOT IN ("
        f"SELECT {order} FROM ts_audit_log ORDER BY created_at DESC, {order} DESC LIMIT ?)",
        (MAX_AUDIT_ROWS,),
    )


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
    with _db(write=False) as conn:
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
        _log_audit(
            conn,
            "rate_save",
            "rate",
            clean_uid,
            f'Set pay rate for {user_name or clean_uid}: ${rate:.2f}/{"shift" if pay_mode == "per_shift" else "hr"}',
            actor_name,
        )
        row = conn.execute("SELECT * FROM ts_member_rates WHERE user_id=?", (clean_uid,)).fetchone()
        out = dict(row)
        out["rate"] = round(float(out.get("rate") or 0), 2)
        out["night_rate"] = round(float(out["night_rate"]), 2) if out.get("night_rate") is not None else None
        return out


def delete_member_rate(user_id: str, actor_name: str = "") -> bool:
    clean_uid = str(user_id or "").strip()[:80]
    if not clean_uid:
        return False
    with _db() as conn:
        existing = conn.execute("SELECT user_name FROM ts_member_rates WHERE user_id=?", (clean_uid,)).fetchone()
        cur = conn.execute("DELETE FROM ts_member_rates WHERE user_id=?", (clean_uid,))
        if cur.rowcount > 0:
            label = (existing["user_name"] if existing and existing["user_name"] else clean_uid)
            _log_audit(conn, "rate_delete", "rate", clean_uid, f"Cleared pay rate for {label}", actor_name)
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


def _parse_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _parse_num_range(value: object, label: str, lo: float, hi: float, *, as_int: bool = False) -> float | int:
    if isinstance(value, bool):
        raise ValueError(f"Invalid {label}.")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {label}.") from exc
    if not math.isfinite(num) or num < lo or num > hi:
        raise ValueError(f"{label.capitalize()} must be between {lo:g} and {hi:g}.")
    return int(round(num)) if as_int else round(num, 2)


def _format_payroll_settings(row: sqlite3.Row | None) -> dict:
    if not row:
        return dict(DEFAULT_PAYROLL_SETTINGS)
    return {
        "break_minutes": int(row["break_minutes"] or 0),
        "break_min_hours": round(float(row["break_min_hours"] if row["break_min_hours"] is not None else 6.0), 2),
        "overtime_enabled": bool(row["overtime_enabled"]),
        "overtime_weekly_hours": round(float(row["overtime_weekly_hours"] if row["overtime_weekly_hours"] is not None else 40.0), 2),
        "overtime_multiplier": round(float(row["overtime_multiplier"] if row["overtime_multiplier"] is not None else 1.5), 2),
        "holiday_multiplier": round(float(row["holiday_multiplier"] if row["holiday_multiplier"] is not None else 1.0), 2),
        "paid_vacation": bool(row["paid_vacation"]),
        "paid_sick": bool(row["paid_sick"]),
        "paid_leave_hours": round(float(row["paid_leave_hours"] if row["paid_leave_hours"] is not None else 8.0), 2),
        "updated_by": str(row["updated_by"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def get_payroll_settings() -> dict:
    with _db(write=False) as conn:
        row = conn.execute("SELECT * FROM ts_payroll_settings WHERE id='default'").fetchone()
        return _format_payroll_settings(row)


def update_payroll_settings(payload: dict, actor_name: str = "") -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Invalid payroll settings payload.")
    with _db() as conn:
        cur = _format_payroll_settings(conn.execute("SELECT * FROM ts_payroll_settings WHERE id='default'").fetchone())
        break_minutes = _parse_num_range(payload.get("break_minutes", cur["break_minutes"]), "break minutes", 0, 180, as_int=True)
        break_min_hours = _parse_num_range(payload.get("break_min_hours", cur["break_min_hours"]), "break minimum hours", 0, 24)
        overtime_enabled = _parse_bool(payload.get("overtime_enabled", cur["overtime_enabled"]))
        overtime_weekly_hours = _parse_num_range(payload.get("overtime_weekly_hours", cur["overtime_weekly_hours"]), "overtime weekly hours", 1, 168)
        overtime_multiplier = _parse_num_range(payload.get("overtime_multiplier", cur["overtime_multiplier"]), "overtime multiplier", 1.0, 5.0)
        holiday_multiplier = _parse_num_range(payload.get("holiday_multiplier", cur["holiday_multiplier"]), "holiday multiplier", 1.0, 5.0)
        paid_vacation = _parse_bool(payload.get("paid_vacation", cur["paid_vacation"]))
        paid_sick = _parse_bool(payload.get("paid_sick", cur["paid_sick"]))
        paid_leave_hours = _parse_num_range(payload.get("paid_leave_hours", cur["paid_leave_hours"]), "paid leave hours", 0, 24)
        iso = _utc_iso_now()
        conn.execute(
            "INSERT INTO ts_payroll_settings("
            "id, break_minutes, break_min_hours, overtime_enabled, overtime_weekly_hours, overtime_multiplier, "
            "holiday_multiplier, paid_vacation, paid_sick, paid_leave_hours, updated_by, updated_at"
            ") VALUES('default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "break_minutes=excluded.break_minutes, break_min_hours=excluded.break_min_hours, "
            "overtime_enabled=excluded.overtime_enabled, overtime_weekly_hours=excluded.overtime_weekly_hours, "
            "overtime_multiplier=excluded.overtime_multiplier, holiday_multiplier=excluded.holiday_multiplier, "
            "paid_vacation=excluded.paid_vacation, paid_sick=excluded.paid_sick, "
            "paid_leave_hours=excluded.paid_leave_hours, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (
                break_minutes,
                break_min_hours,
                1 if overtime_enabled else 0,
                overtime_weekly_hours,
                overtime_multiplier,
                holiday_multiplier,
                1 if paid_vacation else 0,
                1 if paid_sick else 0,
                paid_leave_hours,
                str(actor_name or "")[:80],
                iso,
            ),
        )
        _log_audit(
            conn,
            "settings_update",
            "settings",
            "default",
            f"Updated payroll rules (break {break_minutes}m, OT {'on' if overtime_enabled else 'off'}, holiday {holiday_multiplier:g}x)",
            actor_name,
        )
        row = conn.execute("SELECT * FROM ts_payroll_settings WHERE id='default'").fetchone()
        return _format_payroll_settings(row)


def list_payroll_adjustments(range_start: str, range_end: str) -> list[dict]:
    with _db(write=False) as conn:
        rows = conn.execute(
            "SELECT * FROM ts_payroll_adjustments WHERE effective_date>=? AND effective_date<=? "
            "ORDER BY effective_date ASC, created_at ASC",
            (range_start, range_end),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["amount"] = round(float(item.get("amount") or 0), 2)
            out.append(item)
        return out


def create_payroll_adjustment(payload: dict, actor_name: str = "") -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Invalid payroll adjustment payload.")
    uid = str(payload.get("user_id") or "").strip()[:80]
    if not uid:
        raise ValueError("Team member ID is required.")
    uname = str(payload.get("user_name") or "").strip()[:80]
    eff = parse_ymd(payload.get("effective_date"))
    if not eff:
        raise ValueError("Provide a valid effective date (YYYY-MM-DD).")
    kind = str(payload.get("kind") or "bonus").strip().lower()
    if kind not in VALID_ADJUSTMENT_KINDS:
        raise ValueError("Adjustment kind must be 'bonus' or 'deduction'.")
    amount = _parse_money(payload.get("amount"), "amount", allow_none=False)
    if amount is None or amount <= 0:
        raise ValueError("Adjustment amount must be greater than 0.")
    reason = str(payload.get("reason") or "").strip()[:180]
    adj_id = "adj_" + secrets.token_hex(8)
    iso = _utc_iso_now()
    with _db() as conn:
        conn.execute(
            "INSERT INTO ts_payroll_adjustments("
            "id, user_id, user_name, effective_date, kind, amount, reason, created_by, created_at"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (adj_id, uid, uname, eff.isoformat(), kind, amount, reason, str(actor_name or "")[:80], iso),
        )
        sign = "+" if kind == "bonus" else "-"
        _log_audit(
            conn,
            "adjustment_add",
            "adjustment",
            adj_id,
            f"Added {kind} {sign}${amount:.2f} for {uname or uid} ({eff.isoformat()})",
            actor_name,
        )
        row = conn.execute("SELECT * FROM ts_payroll_adjustments WHERE id=?", (adj_id,)).fetchone()
        out = dict(row)
        out["amount"] = round(float(out.get("amount") or 0), 2)
        return out


def update_payroll_adjustment(adj_id: str, payload: dict, actor_name: str = "") -> dict | None:
    clean_id = str(adj_id or "").strip()[:80]
    if not clean_id:
        return None
    if not isinstance(payload, dict):
        raise ValueError("Invalid payroll adjustment payload.")
    with _db() as conn:
        existing = conn.execute("SELECT * FROM ts_payroll_adjustments WHERE id=?", (clean_id,)).fetchone()
        if not existing:
            return None
        cur = dict(existing)
        eff = parse_ymd(payload.get("effective_date", cur["effective_date"]))
        if not eff:
            raise ValueError("Provide a valid effective date (YYYY-MM-DD).")
        kind = str(payload.get("kind", cur["kind"]) or "bonus").strip().lower()
        if kind not in VALID_ADJUSTMENT_KINDS:
            raise ValueError("Adjustment kind must be 'bonus' or 'deduction'.")
        amount = _parse_money(payload.get("amount", cur["amount"]), "amount", allow_none=False)
        if amount is None or amount <= 0:
            raise ValueError("Adjustment amount must be greater than 0.")
        reason = str(payload.get("reason", cur["reason"]) or "").strip()[:180]
        conn.execute(
            "UPDATE ts_payroll_adjustments SET effective_date=?, kind=?, amount=?, reason=? WHERE id=?",
            (eff.isoformat(), kind, amount, reason, clean_id),
        )
        label = cur.get("user_name") or cur.get("user_id")
        sign = "+" if kind == "bonus" else "-"
        _log_audit(
            conn,
            "adjustment_update",
            "adjustment",
            clean_id,
            f"Updated {kind} {sign}${amount:.2f} for {label} ({eff.isoformat()})",
            actor_name,
        )
        row = conn.execute("SELECT * FROM ts_payroll_adjustments WHERE id=?", (clean_id,)).fetchone()
        out = dict(row)
        out["amount"] = round(float(out.get("amount") or 0), 2)
        return out


def delete_payroll_adjustment(adj_id: str, actor_name: str = "") -> bool:
    clean_id = str(adj_id or "").strip()[:80]
    if not clean_id:
        return False
    with _db() as conn:
        existing = conn.execute("SELECT user_name, user_id, kind, amount FROM ts_payroll_adjustments WHERE id=?", (clean_id,)).fetchone()
        if not existing:
            return False
        cur = conn.execute("DELETE FROM ts_payroll_adjustments WHERE id=?", (clean_id,))
        if cur.rowcount > 0:
            label = existing["user_name"] or existing["user_id"]
            _log_audit(
                conn,
                "adjustment_delete",
                "adjustment",
                clean_id,
                f'Removed {existing["kind"]} ${float(existing["amount"]):.2f} for {label}',
                actor_name,
            )
            return True
        return False


def _validate_period_key(period_key: object) -> str:
    raw = str(period_key or "").strip()
    m = PERIOD_KEY_RE.match(raw)
    if not m:
        raise ValueError("Invalid payroll period key (expected YYYY-MM-DD..YYYY-MM-DD).")
    d1 = parse_ymd(m.group(1))
    d2 = parse_ymd(m.group(2))
    if not d1 or not d2 or d2 < d1:
        raise ValueError("Invalid payroll period date bounds.")
    return f"{d1.isoformat()}..{d2.isoformat()}"


def list_payouts(period_key: str) -> dict[str, dict]:
    clean_period = _validate_period_key(period_key)
    with _db(write=False) as conn:
        rows = conn.execute(
            "SELECT * FROM ts_payroll_payouts WHERE period_key=?",
            (clean_period,),
        ).fetchall()
        return {str(r["user_id"]): dict(r) for r in rows}


def upsert_payout(period_key: str, user_id: str, payload: dict, actor_name: str = "") -> dict:
    clean_period = _validate_period_key(period_key)
    clean_uid = str(user_id or "").strip()[:80]
    if not clean_uid:
        raise ValueError("Team member ID is required.")
    if not isinstance(payload, dict):
        raise ValueError("Invalid payout payload.")
    status = str(payload.get("status") or "pending").strip().lower()
    if status not in VALID_PAYOUT_STATUSES:
        raise ValueError("Payout status must be 'pending', 'approved', or 'paid'.")
    note = str(payload.get("note") or "").strip()[:180]
    uname = str(payload.get("user_name") or "").strip()[:80]
    iso = _utc_iso_now()
    with _db() as conn:
        existing = conn.execute(
            "SELECT status, paid_at, user_name FROM ts_payroll_payouts WHERE period_key=? AND user_id=?",
            (clean_period, clean_uid),
        ).fetchone()
        if status == "paid":
            paid_at = existing["paid_at"] if (existing and existing["status"] == "paid" and existing["paid_at"]) else iso
        else:
            paid_at = ""
        final_name = uname or (existing["user_name"] if existing else "")
        conn.execute(
            "INSERT INTO ts_payroll_payouts(period_key, user_id, user_name, status, note, paid_at, updated_by, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(period_key, user_id) DO UPDATE SET "
            "user_name=CASE WHEN excluded.user_name<>'' THEN excluded.user_name ELSE ts_payroll_payouts.user_name END, "
            "status=excluded.status, note=excluded.note, paid_at=excluded.paid_at, "
            "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (clean_period, clean_uid, final_name, status, note, paid_at, str(actor_name or "")[:80], iso),
        )
        _log_audit(
            conn,
            "payout_update",
            "payout",
            f"{clean_period}:{clean_uid}",
            f"Marked {final_name or clean_uid} as {status} ({clean_period})",
            actor_name,
        )
        row = conn.execute(
            "SELECT * FROM ts_payroll_payouts WHERE period_key=? AND user_id=?",
            (clean_period, clean_uid),
        ).fetchone()
        return dict(row)


def bulk_upsert_payouts(period_key: str, members: list, status: str, note: str = "", actor_name: str = "") -> dict[str, dict]:
    clean_period = _validate_period_key(period_key)
    clean_status = str(status or "").strip().lower()
    if clean_status not in VALID_PAYOUT_STATUSES:
        raise ValueError("Payout status must be 'pending', 'approved', or 'paid'.")
    if not isinstance(members, list) or not members:
        raise ValueError("Provide at least one team member to update.")
    if len(members) > MAX_BULK_PAYOUTS:
        raise ValueError(f"Cannot update more than {MAX_BULK_PAYOUTS} payouts at once.")
    clean_note = str(note or "").strip()[:180]
    iso = _utc_iso_now()
    prepared: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in members:
        if not isinstance(item, dict):
            raise ValueError("Invalid member entry in bulk payout update.")
        uid = str(item.get("user_id") or "").strip()[:80]
        if not uid:
            raise ValueError("Every payout entry requires a user_id.")
        if uid in seen:
            continue
        seen.add(uid)
        prepared.append((uid, str(item.get("user_name") or "").strip()[:80]))
    with _db() as conn:
        for uid, uname in prepared:
            existing = conn.execute(
                "SELECT status, paid_at, note, user_name FROM ts_payroll_payouts WHERE period_key=? AND user_id=?",
                (clean_period, uid),
            ).fetchone()
            if clean_status == "paid":
                paid_at = existing["paid_at"] if (existing and existing["status"] == "paid" and existing["paid_at"]) else iso
            else:
                paid_at = ""
            final_note = clean_note if clean_note else (existing["note"] if existing else "")
            final_name = uname or (existing["user_name"] if existing else "")
            conn.execute(
                "INSERT INTO ts_payroll_payouts(period_key, user_id, user_name, status, note, paid_at, updated_by, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(period_key, user_id) DO UPDATE SET "
                "user_name=CASE WHEN excluded.user_name<>'' THEN excluded.user_name ELSE ts_payroll_payouts.user_name END, "
                "status=excluded.status, note=excluded.note, paid_at=excluded.paid_at, "
                "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                (clean_period, uid, final_name, clean_status, final_note, paid_at, str(actor_name or "")[:80], iso),
            )
        _log_audit(
            conn,
            "payout_bulk",
            "payout",
            clean_period,
            f"Marked {len(prepared)} agents as {clean_status} ({clean_period})",
            actor_name,
        )
        rows = conn.execute("SELECT * FROM ts_payroll_payouts WHERE period_key=?", (clean_period,)).fetchall()
        return {str(r["user_id"]): dict(r) for r in rows}
