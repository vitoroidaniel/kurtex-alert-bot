"""Shift validation and scheduling shared by both storage engines."""
import re
import zoneinfo
from datetime import datetime, time, timedelta
from typing import Optional

from backend.core.app_time import utc_now

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _validate_time(value: str, label: str) -> str:
    text = str(value or "").strip()
    if not _TIME_RE.fullmatch(text):
        raise ValueError(f"{label} must be in HH:MM 24-hour format (e.g. 06:30).")
    return text


def _parse_time(value: str) -> time:
    hh, mm = map(int, value.split(":"))
    return time(hh, mm)


def _validate_days(days) -> list[int]:
    if not isinstance(days, list) or not days:
        raise ValueError("Select at least one day of the week.")
    cleaned = sorted({int(d) for d in days})
    if any(d < 0 or d > 6 for d in cleaned):
        raise ValueError("Days must be integers between 0 (Mon) and 6 (Sun).")
    return cleaned


def _validate_timezone(tz_name: str) -> str:
    text = str(tz_name or "America/Chicago").strip() or "America/Chicago"
    try:
        zoneinfo.ZoneInfo(text)
    except Exception as exc:
        raise ValueError(f"Unknown timezone: {text}") from exc
    return text


def is_shift_active_at(shift: dict, now_utc: Optional[datetime] = None) -> bool:
    """Evaluate a shift schedule in its own timezone, handling overnight wraps accurately."""
    if not shift.get("enabled"):
        return False
    days = set(shift.get("days") or [])
    if not days:
        return False
    try:
        tz = zoneinfo.ZoneInfo(shift.get("timezone") or "America/Chicago")
    except Exception:
        tz = zoneinfo.ZoneInfo("America/Chicago")
    ref = (now_utc or utc_now()).astimezone(tz)
    now_t = ref.time().replace(second=0, microsecond=0)
    weekday = ref.weekday()
    start_t = _parse_time(shift["start_time"])
    end_t = _parse_time(shift["end_time"])
    if start_t < end_t:
        return weekday in days and (start_t <= now_t < end_t)
    # Overnight window (e.g. 23:00 -> 07:00): after midnight belongs to the day it started.
    if now_t >= start_t:
        return weekday in days
    if now_t < end_t:
        prev_day = (ref - timedelta(days=1)).weekday()
        return prev_day in days
    return False
