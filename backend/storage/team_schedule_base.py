"""Database, change log and shared checks of the team schedule and its payroll."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from backend.storage.db import chosen_database


DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_AUDIT_ROWS = 500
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
