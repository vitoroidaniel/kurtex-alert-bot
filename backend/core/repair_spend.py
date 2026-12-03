"""Manager-only repair cost reporting over recorded maintenance cases.

Amounts are case-level USD totals, not verified payments. All calendar windows
use Central Time and report date (opened date for legacy records).
"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re

from backend.core.app_time import chicago_date_str, chicago_now
from backend.core.test_case_rules import is_auto_test_report

_AMOUNT = re.compile(r"(?i)^(?:USD\s*)?\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s*(?:USD|US\s*dollars?)?$")


def amount_cents(raw):
    """Reject ambiguous totals, other currencies, estimates, and negative values."""
    if raw is None or isinstance(raw, bool):
        return None
    match = _AMOUNT.fullmatch(str(raw).strip())
    if not match:
        return None
    try:
        amount = Decimal(match[1].replace(",", "") + "." + (match[2] or "0"))
        return int(amount * 100) if 0 <= amount <= 250000 else None
    except (InvalidOperation, ValueError):
        return None


def period_bounds(period, anchor=""):
    try:
        day = date.fromisoformat(anchor) if anchor else chicago_now().date()
        if day.year < 1900 or day.year > 9998:
            raise ValueError()
        if period == "day":
            return day, day + timedelta(days=1)
        if period == "week":
            start = day - timedelta(days=day.weekday())
            return start, start + timedelta(days=7)
        if period == "month":
            start = day.replace(day=1)
            return start, date(day.year + (day.month == 12), day.month % 12 + 1, 1)
        if period == "year":
            return date(day.year, 1, 1), date(day.year + 1, 1, 1)
    except (ValueError, OverflowError):
        raise ValueError("Invalid calendar date.") from None
    raise ValueError("Period must be day, week, month or year.")


def _text(value):
    return " ".join(str(value or "").split())


def _new(name):
    return {"name": name, "cases": 0, "priced": 0, "total_cents": 0, "max_cents": None}


def _add(row, cents):
    row["cases"] += 1
    if cents is not None:
        row["priced"] += 1
        row["total_cents"] += cents
        row["max_cents"] = max(row["max_cents"] or 0, cents)


def _finish(row):
    return {**row, "average_cents": round(row["total_cents"] / row["priced"]) if row["priced"] else None}


def build_repair_spend(cases, start, end, period, equipment="all", dataset="real"):
    groups = {name: {} for name in ("shops", "drivers", "units", "categories", "equipment", "agents")}
    overall = _new("All repairs")
    previous_total = _new("Previous period")
    today = chicago_now().date()
    previous_start, previous_end = period_bounds(period, (start - timedelta(days=1)).isoformat())
    # Compare a period in progress to the same number of calendar days in its predecessor.
    if start <= today < end:
        previous_end = min(previous_end, previous_start + (today - start) + timedelta(days=1))
    start_key, end_key = start.isoformat(), end.isoformat()
    previous_start_key, previous_end_key = previous_start.isoformat(), previous_end.isoformat()
    previous_seen = set()
    closed = _new("Closed")
    active = _new("Not closed")
    buckets = {}
    day = start
    while day < end:
        key = day.strftime("%Y-%m") if period == "year" else day.isoformat()
        buckets.setdefault(key, _new(key))
        day += timedelta(days=1)
    tiers = [_new("Under $500"), _new("$500–$999.99"), _new("$1,000–$4,999.99"), _new("$5,000+")]
    expensive = []
    seen = set()
    undated = 0
    excluded_simulated = 0
    latest_report = ""
    for case in cases:
        if not isinstance(case, dict):
            continue
        synthetic = bool(case.get("synthetic_dataset") or
                         str(case.get("id") or "").startswith(("stg-load-v1-", "stg-capacity-v2-")))
        if (case.get("is_test") or case.get("is_testing") or
                str(case.get("board_stage") or "").lower() == "test" or is_auto_test_report(case)):
            continue
        status = str(case.get("status") or "").lower()
        if status in ("missed", "deleted", "cancelled", "canceled"):
            continue
        if not (status == "reported" or case.get("report_data") or
                (case.get("unit_number") and case.get("issue_text"))):
            continue
        kind = _text(case.get("vehicle_type")).lower() or "Unknown"
        if equipment != "all" and kind != equipment:
            continue
        stamp = chicago_date_str(case.get("reported_at")) or chicago_date_str(case.get("opened_at"))
        if synthetic != (dataset == "simulation"):
            if synthetic and stamp and start_key <= stamp < end_key:
                excluded_simulated += 1
            continue
        if not stamp:
            undated += 1
            continue
        latest_report = max(latest_report, stamp)
        in_current = start_key <= stamp < end_key
        in_previous = previous_start_key <= stamp < previous_end_key
        if not in_current and not in_previous:
            continue
        cid = _text(case.get("id"))
        if in_previous:
            if cid and cid in previous_seen:
                continue
            if cid:
                previous_seen.add(cid)
            raw = case.get("amount")
            if raw is None or str(raw).strip() == "":
                raw = case.get("repair_amount")
            _add(previous_total, amount_cents(raw))
            continue
        if cid and cid in seen:
            continue
        if cid:
            seen.add(cid)
        raw = case.get("amount")
        if raw is None or str(raw).strip() == "":
            raw = case.get("repair_amount")
        cents = amount_cents(raw)
        driver = _text(case.get("report_driver") or case.get("driver_name")) or "Unknown driver"
        shop = _text(case.get("shop_info")) or "Unknown shop"
        unit = _text(case.get("unit_number"))
        unit_label = (kind.title() + " · " + unit) if unit else "Unknown unit"
        category = _text(case.get("issue_category")) or "Uncategorized"
        agent = _text(case.get("agent_name")) or "Unassigned"
        _add(overall, cents)
        _add(closed if case.get("closed_at") or status in ("closed", "done", "resolved") else active, cents)
        _add(buckets[stamp[:7] if period == "year" else stamp], cents)
        for group, name in (("shops", shop), ("drivers", driver), ("units", unit_label),
                            ("categories", category), ("equipment", kind.title()), ("agents", agent)):
            group_key = name.casefold()
            if group == "agents" and case.get("agent_id"):
                group_key = str(case["agent_id"])
            _add(groups[group].setdefault(group_key, _new(name)), cents)
        if cents is not None:
            index = 0 if cents < 50000 else 1 if cents < 100000 else 2 if cents < 500000 else 3
            _add(tiers[index], cents)
            expensive.append({"id": cid, "date": stamp, "driver": driver, "unit": unit_label,
                              "shop": shop, "issue": _text(case.get("issue_text"))[:300],
                              "status": status, "cost_cents": cents})
    rankings = {}
    for group, rows in groups.items():
        values = list(rows.values())
        rankings[group] = {
            "by_cost": [_finish(r) for r in sorted(values, key=lambda r: (-r["total_cents"], -r["cases"], r["name"].casefold()))[:50]],
            "by_cases": [_finish(r) for r in sorted(values, key=lambda r: (-r["cases"], -r["total_cents"], r["name"].casefold()))[:50]],
            "count": len(values),
        }
    expensive.sort(key=lambda r: (-r["cost_cents"], r["date"], r["id"]))
    return {
        "dataset": dataset, "excluded_simulated": excluded_simulated, "latest_report": latest_report,
        "period": period, "start": start.isoformat(), "end": (end-timedelta(days=1)).isoformat(),
        "previous": (start-timedelta(days=1)).isoformat(), "next": end.isoformat(),
        "today": today.isoformat(), "timezone": "America/Chicago", "currency": "USD",
        "comparison": {**_finish(previous_total), "start": previous_start_key,
                       "end": (previous_end-timedelta(days=1)).isoformat()},
        "summary": {**_finish(overall), "missing_amount": overall["cases"]-overall["priced"], "undated": undated},
        "closed": _finish(closed), "active": _finish(active), "trend": [_finish(r) for r in buckets.values()],
        "tiers": [_finish(r) for r in tiers], "rankings": rankings,
        "expensive": expensive[:50], "expensive_count": len(expensive),
    }
