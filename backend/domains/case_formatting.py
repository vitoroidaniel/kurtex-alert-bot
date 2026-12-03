"""Shared case date, test classification, matching and serialization primitives."""
import re
from collections import Counter
from datetime import datetime
from datetime import timedelta
from backend.ai.maintenance_ai import tokens
from backend.core.app_time import CENTRAL_TZ
from backend.core.app_time import chicago_date_str
from backend.core.app_time import chicago_now
from backend.core.app_time import chicago_timestamp
from flask import g

def valid_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat() == value
    except (TypeError, ValueError):
        return False

def _duplicate_user_names(users=None):
    if users is None:
        try:
            from backend.storage.user_store import get_all_user_dicts
            users = get_all_user_dicts()
        except Exception:
            users = []
    counts = Counter(
        (u.get("name") or u.get("first_name") or "").strip().casefold()
        for u in (users or [])
        if (u.get("name") or u.get("first_name") or "").strip()
    )
    return {k for k, v in counts.items() if v > 1}


def matches_agent(case, user, duplicate_names=None):
    if user.get("id") and case.get("agent_id"):
        return str(case["agent_id"]) == str(user["id"])
    c_uname = norm_uname(case.get("agent_username"))
    u_uname = norm_uname(user.get("username"))
    if u_uname and c_uname:
        return c_uname == u_uname
    name = (user.get("name") or user.get("first_name") or "").strip().casefold()
    if not name or (case.get("agent_name") or "").strip().casefold() != name:
        return False
    # Prevent cross-attribution when two users share the same first name (e.g. two "Daniel"s)
    if c_uname and not u_uname:
        return False
    if case.get("agent_id") and not user.get("id"):
        return False
    if duplicate_names and name in duplicate_names:
        return False
    return True

def top_units_for(cases, limit):
    counts = Counter((c["unit_number"].strip(), c["vehicle_type"].strip().lower()) for c in cases if c["unit_number"].strip())
    return [{"unit":u, "vtype":vt, "count":n} for (u,vt),n in counts.most_common(limit)]

def csv_cell(value):
    text = str(value or "")
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


CHI_TZ = CENTRAL_TZ

def today_str():
    return chicago_now().date().isoformat()

def week_start_str():
    now = chicago_now()
    return (now - timedelta(days=now.weekday())).date().isoformat()

def month_start_str():
    return chicago_now().date().replace(day=1).isoformat()

def fmt_dt(iso):
    if not iso: return "вЂ”"
    try:
        dt = chicago_timestamp(iso)
        return dt.strftime("%b %d %H:%M") if dt else "вЂ”"
    except: return str(iso)[:16]

def norm_uname(u):
    """Normalize a Telegram username for comparison: strip whitespace, leading '@', lowercase."""
    return (u or "").strip().lstrip("@").lower()

def case_local_date(c):
    """The case's opened_at date, converted to America/Chicago (naive timestamps are assumed UTC)."""
    iso = c.get("opened_at") if isinstance(c, dict) else c
    if not iso: return ""
    return chicago_date_str(iso) or (iso or "")[:10]

def fmt_secs(secs):
    if secs is None: return "вЂ”"
    secs = int(secs)
    if secs < 60: return f"{secs}s"
    if secs < 3600: return f"{secs//60}m {secs%60}s"
    return f"{secs//3600}h {(secs%3600)//60}m"

from backend.core.test_case_rules import (
    TESTING_GROUPS,
    _TEST_GROUP_RE,
    is_auto_test_report,
    is_test_group_name,
)


def is_testing(c):
    if not isinstance(c, dict):
        return False
    # Recognize the exact markers used by the retired staging fixture
    # generators. A real report mentioning a test is not a fixture.
    cid = str(c.get("id") or c.get("full_id") or "")
    generated = (
        (c.get("synthetic_dataset") == "staging-load-v1" and
         re.fullmatch(r"stg-load-v1-[0-9]+", cid) is not None)
        or (c.get("synthetic_dataset") == "staging-capacity-v2" and
            re.fullmatch(r"stg-capacity-v2-[0-9]+", cid) is not None)
    )
    return bool(c.get("is_test") or c.get("is_testing") or generated)


def is_history_test_case(c):
    """Identify test-lane, testing-group, or test-text dummy cases to omit from Case History."""
    if not isinstance(c, dict):
        return False
    if is_testing(c) or str(c.get("board_stage") or "").strip().lower() == "test":
        return True
    return is_auto_test_report(c)

def build_phrase_pattern(q):
    """Compile a case-insensitive, whole-word/phrase regex for exact keyword matching.
    'air' won't match inside 'repair'; 'oil leak' matches only as a contiguous phrase."""
    tokens = [re.escape(t) for t in re.split(r"\s+", (q or "").strip()) if t]
    if not tokens:
        return None
    return re.compile(r"\b" + r"\s+".join(tokens) + r"\b", re.IGNORECASE)

