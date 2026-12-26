"""Everything Kurtex knows about one unit, for Unit Studio on the dashboard.

Money follows backend/ai/fleet_expenses.py, so a unit costs the same here and on Fleet Expenses.
A case that names several units keeps its cost on the case: it is shown separately and not added to one unit.
"""
import re
from collections import defaultdict
from datetime import date
from urllib.parse import quote

from backend.ai.fleet_expenses import _NO_SHOP, case_expense_items, case_total_cents, expense_test_case, summarize
from backend.storage.unit_tags import equipment_map, has_unit, unit_tags

DONE = {"done", "resolved", "closed"}
_NOBODY = {"", "unknown", "none", "n/a", "na", "-", "—", "–", "вЂ”", "not provided", "unassigned"}
MAX_CASES = 200
MAX_FILES = 120


def _clean(value):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return "" if text.casefold() in _NOBODY else text


def _issue(case):
    text = _clean(case.get("issue_text") or case.get("description"))
    return re.sub(r"^#?repairs\b[\s:,-]*", "", text, flags=re.I)


def _day(case, local_date):
    try:
        return date.fromisoformat(local_date(case)).isoformat()
    except (TypeError, ValueError):
        return ""


def _shop(value):
    """The first line without a price at its end: "Love's 4471 - $550" is "Love's 4471"."""
    text = str(value or "").strip().split("\n")[0]
    text = _clean(re.sub(r"\s*[-–—·|]\s*\$[\d,]+(?:\.\d{1,2})?\s*$", "", text))
    return "" if text.casefold() in _NO_SHOP else text


def months_back(today, count=12):
    year, month, out = today.year, today.month, []
    for _ in range(count):
        out.append(f"{year:04d}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return out[::-1]


def rank(cases, unit, kind):
    """Where the unit stands among the units of its type by what was spent on them."""
    totals = defaultdict(int)
    for case in cases:
        tags = unit_tags(case.get("unit_number"))
        if len(tags) != 1 or expense_test_case(case) or str(case.get("status") or "").lower() == "missed":
            continue
        if equipment_map(case).get(tags[0], "") == kind:
            totals[tags[0].lstrip("#").upper()] += case_total_cents(case)
    paid = {name: cents for name, cents in totals.items() if cents > 0}
    mine = paid.get(unit.lstrip("#").strip().upper())
    if not mine or len(paid) < 5:
        return None
    return {"place": 1 + sum(cents > mine for cents in paid.values()), "units": len(paid)}


def build(cases, unit, kind, *, local_date, today, resolver, person, when, media, money=True):
    key = unit.lstrip("#").strip().upper()
    mine = [c for c in cases if isinstance(c, dict) and has_unit(c.get("unit_number"), unit) and not expense_test_case(c)]

    def type_of(case):
        return equipment_map(case).get(key, "")
    if kind:
        mine = [c for c in mine if type_of(c) in ("", kind)]
    mine.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
    kind = kind or next((type_of(c) for c in mine if type_of(c)), "")

    drivers, shops, issues, together, kinds = {}, {}, {}, {}, {}

    def count(book, name, day, **more):
        item = book.setdefault(name.casefold(), {"name": name, "count": 0, "last": "", "cents": 0})
        item["count"] += 1
        if day > item["last"]:
            item["last"] = day
            item["name"] = name
        for field, value in more.items():
            item[field] += value

    rows, invoices, files, days = [], [], [], []
    done = shared_count = shared_cents = 0
    for case in mine:
        cid, day = str(case.get("id") or ""), _day(case, local_date)
        tags = [t for t in unit_tags(case.get("unit_number"))]
        others = [t.lstrip("#") for t in tags if t.lstrip("#").upper() != key]
        closed = str(case.get("status") or "").lower() in DONE
        done += closed
        if day:
            days.append(day)
        cents, items = case_expense_items(case)
        cents = cents if cents and cents > 0 else 0
        issue = _issue(case)
        category = str((resolver(case) or ("", ""))[0] or "").strip()
        driver = _clean(case.get("report_driver") or case.get("driver_name"))
        if driver:
            count(drivers, driver, day)
        if issue:
            count(issues, re.sub(r"[.!?]+$", "", issue)[:160], day)
        if category:
            count(kinds, category, day, cents=0 if others else cents)
        for other in others:
            count(together, other, day)
        if others:
            shared_count += 1
            shared_cents += cents
        named = {}
        for item in items:
            name = _shop(item.get("shop"))
            if name:
                named[name] = named.get(name, 0) + item["cents"]
        name = _shop(case.get("shop_info"))
        if not named and name:
            named[name] = cents
        for name, paid in named.items():
            count(shops, name, day, cents=0 if others else paid)
        proofs = 0
        base = "/api/workspace/cases/" + quote(cid, safe="") + "/attachments/"
        for a in case.get("workspace_attachments") or []:
            if not isinstance(a, dict) or not a.get("id"):
                continue
            proof = str(a.get("category") or "").lower() == "proof"
            record = {"id": str(a["id"]), "case_id": cid, "name": str(a.get("name") or "File"), "url": base + quote(str(a["id"]), safe=""),
                      "at": str(a.get("created_at") or ""), "day": day, "issue": issue[:120]}
            if proof:
                proofs += 1
                record["kind"] = str(a.get("proof_type") or "other").lower()
                if money:
                    record["cents"] = cents or None
                invoices.append(record)
            else:
                files.append(record)
        for a in media(case):
            files.append({"case_id": cid, "index": a["index"], "name": a["name"], "type": a["type"], "previewable": a["previewable"],
                          "url": f"/api/cases/{quote(cid, safe='')}/media/{a['index']}", "at": str(case.get("reported_at") or case.get("opened_at") or ""), "day": day, "issue": issue[:120]})
        rows.append({"id": cid, "full_id": cid, "issue_text": issue, "status": case.get("status") or "open", "day": day,
                     "opened": when(case.get("opened_at")), "opened_at": str(case.get("opened_at") or ""), "agent": _clean(person(case)), "driver": driver, "category": category,
                     "priority": case.get("priority") or "", "stage": case.get("board_stage") or "", "location": _clean(case.get("location")),
                     "shop": next(iter(named), ""), "with": others, "proofs": proofs, "vehicle_type": kind,
                     "unit_number": unit.lstrip("#").strip(), **({"cents": cents or None} if money else {})})

    def ranked(book, least=1, by=("count",)):
        found = [v for v in book.values() if v["count"] >= least]
        found.sort(key=lambda v: v["last"], reverse=True)
        found.sort(key=lambda v: tuple(-v[f] for f in by))
        if not money:
            for v in found:
                v.pop("cents", None)
        return found
    newest = lambda x: str(x.get("at") or x.get("day") or "")
    invoices.sort(key=newest, reverse=True)
    files.sort(key=newest, reverse=True)
    out = {"unit": unit.lstrip("#").strip(), "vtype": kind, "total": len(mine), "done": done, "open": len(mine) - done,
           "first": min(days, default=""), "last": max(days, default=""), "cases": rows[:MAX_CASES],
           "repeats": ranked(issues, 2)[:6], "drivers": ranked(drivers)[:8], "drivers_total": len(drivers),
           "shops": ranked(shops, by=("cents", "count") if money else ("count",))[:8], "shops_total": len(shops),
           "together": ranked(together)[:8], "kinds": ranked(kinds)[:8],
           "invoices": invoices[:MAX_FILES], "invoices_total": len(invoices), "files": files[:MAX_FILES], "files_total": len(files), "money": None}
    if money:
        alone = [c for c in mine if len(unit_tags(c.get("unit_number"))) == 1]
        report = summarize(alone, local_date, "", today.isoformat(), resolver)
        spent = {x["label"]: x["cents"] for x in report["trend"]}
        labels = months_back(today)
        out["money"] = {"total_cents": report["total_cents"], "priced": report["priced"], "average_cents": report["average_cents"],
                        "highest_cents": report["highest_cents"], "year_cents": sum(spent.get(m, 0) for m in labels),
                        "months": [{"label": m, "cents": spent.get(m, 0)} for m in labels],
                        "kinds": [{"name": x["label"], "count": x["count"], "cents": x["cents"]} for x in report["categories"]][:8],
                        "no_invoice": report["missing_invoice"], "shared_count": shared_count, "shared_cents": shared_cents,
                        "rank": rank(cases, unit, kind) if kind else None}
    return out
