"""Team Schedule against the migrated core schema."""
import math
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from contextlib import contextmanager
from psycopg import sql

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
MAX_PAY_RATE = 100000.0
MAX_BULK_BLOCKS = 120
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

def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


def _upsert_member_color(conn, user_id: str, user_name: str, preferred: str = "") -> str:
    pref = str(preferred or "").strip().lower()
    if pref in VALID_COLORS:
        conn.execute(
            "INSERT INTO ts_member_colors(user_id, user_name, color) VALUES(%s, %s, %s) "
            "ON CONFLICT(user_id) DO UPDATE SET user_name=excluded.user_name, color=excluded.color",
            (user_id, user_name, pref),
        )
        return pref
    row = conn.execute("SELECT color FROM ts_member_colors WHERE user_id=%s", (user_id,)).fetchone()
    if row and row["color"] in VALID_COLORS:
        return str(row["color"])
    col = _pick_color(user_id or user_name)
    conn.execute(
        "INSERT INTO ts_member_colors(user_id, user_name, color) VALUES(%s, %s, %s) ON CONFLICT(user_id) DO NOTHING",
        (user_id, user_name, col),
    )
    return col


def _log_audit(
    conn: object,
    action: str,
    entity_type: str,
    entity_id: str,
    summary: str,
    actor_name: str = "",
) -> None:
    conn.execute(
        "INSERT INTO ts_audit_log(id, action, entity_type, entity_id, summary, actor_name, created_at) "
        "VALUES(%s, %s, %s, %s, %s, %s, %s)",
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
    conn.execute(
        "DELETE FROM ts_audit_log WHERE audit_order NOT IN ("
        "SELECT audit_order FROM ts_audit_log ORDER BY created_at DESC, audit_order DESC LIMIT %s)",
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


def _format_payroll_settings(row: dict | None) -> dict:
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


class TeamSchedule:
    parse_ymd = staticmethod(parse_ymd)

    def __init__(self, config):
        self.config = config

    @contextmanager
    def _db(self,write=False):
        with self.config.pg.transaction(read_only=not write) as conn:
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.config.core)))
            if write:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.config.core+":schedule",))
            yield conn

    def resolve_member_colors_batch(self,members):
        saved=self.get_member_colors()
        return {uid:saved.get(uid) or _pick_color(uid or name) for uid,name in members}

    def get_member_colors(self) -> dict[str, str]:
        with self._db() as conn:
            rows = conn.execute("SELECT user_id, color FROM ts_member_colors").fetchall()
            return {str(r["user_id"]): str(r["color"]) for r in rows if r["color"] in VALID_COLORS}


    def list_blocks(self, range_start: str, range_end: str) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM ts_blocks WHERE end_date>=%s AND start_date<=%s "
                "ORDER BY start_date ASC, user_name ASC, id ASC",
                (range_start, range_end),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_block(self, payload: dict, actor_name: str = "") -> dict:
        clean = _validate_block_payload(payload)
        block_id = "ts_" + secrets.token_hex(8)
        iso = _utc_iso_now()
        with self._db(True) as conn:
            color = _upsert_member_color(conn, clean["user_id"], clean["user_name"], clean["preferred_color"])
            conn.execute(
                "INSERT INTO ts_blocks(id, user_id, user_name, title, shift_kind, start_date, end_date, "
                "start_time, end_time, color, note, created_by, created_at, updated_at) "
                "VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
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
            row = conn.execute("SELECT * FROM ts_blocks WHERE id=%s", (block_id,)).fetchone()
            return dict(row)

    def create_blocks_bulk(self, blocks_payload: list[dict], actor_name: str = "", summary_label: str = "") -> list[dict]:
        if not isinstance(blocks_payload, list) or not blocks_payload:
            raise ValueError("Provide at least one schedule block.")
        if len(blocks_payload) > MAX_BULK_BLOCKS:
            raise ValueError(f"Cannot create more than {MAX_BULK_BLOCKS} blocks at once.")
        cleaned = [_validate_block_payload(item) for item in blocks_payload]
        iso = _utc_iso_now()
        created_ids: list[str] = []
        with self._db(True) as conn:
            for clean in cleaned:
                block_id = "ts_" + secrets.token_hex(8)
                color = _upsert_member_color(conn, clean["user_id"], clean["user_name"], clean["preferred_color"])
                conn.execute(
                    "INSERT INTO ts_blocks(id, user_id, user_name, title, shift_kind, start_date, end_date, "
                    "start_time, end_time, color, note, created_by, created_at, updated_at) "
                    "VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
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
            placeholders = ",".join("%s" for _ in created_ids)
            rows = conn.execute(f"SELECT * FROM ts_blocks WHERE id IN ({placeholders})", created_ids).fetchall()
            by_id = {str(r["id"]): dict(r) for r in rows}
            return [by_id[bid] for bid in created_ids if bid in by_id]

    def update_block(self, block_id: str, payload: dict, actor_name: str = "") -> dict | None:
        if not isinstance(payload, dict):
            raise ValueError("Invalid schedule block payload.")
        with self._db(True) as conn:
            existing = conn.execute("SELECT * FROM ts_blocks WHERE id=%s", (block_id,)).fetchone()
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
                "UPDATE ts_blocks SET user_id=%s, user_name=%s, title=%s, shift_kind=%s, start_date=%s, end_date=%s, "
                "start_time=%s, end_time=%s, color=%s, note=%s, updated_at=%s WHERE id=%s",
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
            row = conn.execute("SELECT * FROM ts_blocks WHERE id=%s", (block_id,)).fetchone()
            return dict(row)

    def delete_block(self, block_id: str, actor_name: str = "") -> bool:
        with self._db(True) as conn:
            existing = conn.execute("SELECT title, start_date, end_date FROM ts_blocks WHERE id=%s", (block_id,)).fetchone()
            if not existing:
                return False
            cur = conn.execute("DELETE FROM ts_blocks WHERE id=%s", (block_id,))
            if cur.rowcount > 0:
                span = existing["start_date"] if existing["start_date"] == existing["end_date"] else f"{existing['start_date']} to {existing['end_date']}"
                _log_audit(conn, "delete", "block", block_id, f'Deleted "{existing["title"]}" ({span})', actor_name)
                return True
            return False

    def list_member_rates(self) -> dict[str, dict]:
        with self._db() as conn:
            rows = conn.execute("SELECT * FROM ts_member_rates").fetchall()
            out: dict[str, dict] = {}
            for r in rows:
                item = dict(r)
                uid = str(item["user_id"])
                item["rate"] = round(float(item.get("rate") or 0), 2)
                item["night_rate"] = round(float(item["night_rate"]), 2) if item.get("night_rate") is not None else None
                out[uid] = item
            return out

    def upsert_member_rate(self, user_id: str, payload: dict, actor_name: str = "") -> dict:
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
        with self._db(True) as conn:
            conn.execute(
                "INSERT INTO ts_member_rates(user_id, user_name, pay_mode, rate, night_rate, updated_by, updated_at) "
                "VALUES(%s, %s, %s, %s, %s, %s, %s) "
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
            row = conn.execute("SELECT * FROM ts_member_rates WHERE user_id=%s", (clean_uid,)).fetchone()
            out = dict(row)
            out["rate"] = round(float(out.get("rate") or 0), 2)
            out["night_rate"] = round(float(out["night_rate"]), 2) if out.get("night_rate") is not None else None
            return out

    def delete_member_rate(self, user_id: str, actor_name: str = "") -> bool:
        clean_uid = str(user_id or "").strip()[:80]
        if not clean_uid:
            return False
        with self._db(True) as conn:
            existing = conn.execute("SELECT user_name FROM ts_member_rates WHERE user_id=%s", (clean_uid,)).fetchone()
            cur = conn.execute("DELETE FROM ts_member_rates WHERE user_id=%s", (clean_uid,))
            if cur.rowcount > 0:
                label = (existing["user_name"] if existing and existing["user_name"] else clean_uid)
                _log_audit(conn, "rate_delete", "rate", clean_uid, f"Cleared pay rate for {label}", actor_name)
                return True
            return False

    def year_day_counts(self,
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
        with self._db() as conn:
            rows = conn.execute(
                "SELECT user_id, user_name, start_date, end_date FROM ts_blocks WHERE end_date>=%s AND start_date<=%s",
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

    def list_audit_log(self, limit: int = 60) -> list[dict]:
        safe_limit = max(1, min(int(limit or 60), 200))
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, action, entity_type, entity_id, summary, actor_name, created_at "
                "FROM ts_audit_log ORDER BY created_at DESC, audit_order DESC LIMIT %s",
                (safe_limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_payroll_settings(self) -> dict:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM ts_payroll_settings WHERE id='default'").fetchone()
            return _format_payroll_settings(row)

    def update_payroll_settings(self, payload: dict, actor_name: str = "") -> dict:
        if not isinstance(payload, dict):
            raise ValueError("Invalid payroll settings payload.")
        with self._db(True) as conn:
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
                ") VALUES('default', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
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

    def list_payroll_adjustments(self, range_start: str, range_end: str) -> list[dict]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM ts_payroll_adjustments WHERE effective_date>=%s AND effective_date<=%s "
                "ORDER BY effective_date ASC, created_at ASC",
                (range_start, range_end),
            ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["amount"] = round(float(item.get("amount") or 0), 2)
                out.append(item)
            return out

    def create_payroll_adjustment(self, payload: dict, actor_name: str = "") -> dict:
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
        with self._db(True) as conn:
            conn.execute(
                "INSERT INTO ts_payroll_adjustments("
                "id, user_id, user_name, effective_date, kind, amount, reason, created_by, created_at"
                ") VALUES(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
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
            row = conn.execute("SELECT * FROM ts_payroll_adjustments WHERE id=%s", (adj_id,)).fetchone()
            out = dict(row)
            out["amount"] = round(float(out.get("amount") or 0), 2)
            return out

    def delete_payroll_adjustment(self, adj_id: str, actor_name: str = "") -> bool:
        clean_id = str(adj_id or "").strip()[:80]
        if not clean_id:
            return False
        with self._db(True) as conn:
            existing = conn.execute("SELECT user_name, user_id, kind, amount FROM ts_payroll_adjustments WHERE id=%s", (clean_id,)).fetchone()
            if not existing:
                return False
            cur = conn.execute("DELETE FROM ts_payroll_adjustments WHERE id=%s", (clean_id,))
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
