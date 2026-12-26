"""Pay rates, adjustments and payouts of the team schedule."""
from __future__ import annotations

import math
import re
import secrets
import sqlite3

from backend.storage.team_schedule_base import _db, _log_audit, _utc_iso_now, parse_ymd


VALID_PAY_MODES = frozenset({"hourly", "per_shift"})
VALID_ADJUSTMENT_KINDS = frozenset({"bonus", "deduction"})
VALID_PAYOUT_STATUSES = frozenset({"pending", "approved", "paid"})
PERIOD_KEY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$")
MAX_PAY_RATE = 100000.0
MAX_BULK_PAYOUTS = 200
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
