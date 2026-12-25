"""Everything Home shows, from one pass over the cases.

The numbers follow the Live Board: the same cases, grouped by the lanes that
really exist there, with the board's own "Done" lane kept apart from open work.
"""
from __future__ import annotations

from collections import Counter
from datetime import timedelta

URGENT = {"critical", "urgent", "high", "high priority"}
CLOSED = {"done", "resolved", "closed"}
NOBODY = {"", "—", "вЂ”", "unassigned", "none"}
BOARD_SINCE = "2026-10-12"  # the first day of the Live Board
FAMILIES = (
    ("tire and wheel", ("tire", "tyre", "wheel", "hub", "bearing", "seal")),
    ("air and suspension", ("air bag", "suspension", "air leak", "shock")),
    ("brake", ("brake", "abs")),
    ("electrical", ("electrical", "battery", "voltage", "alternator", "wiring")),
    ("cooling", ("coolant", "radiator", "overheat", "cooling")),
    ("reefer", ("reefer", "thermo king", "carrier unit", "temperature", "setpoint")),
    ("engine and emissions", ("engine", "oil pressure", "misfire", "def", "dpf")),
    ("lighting", ("light", "lamp", "headlight", "marker")),
    ("fuel", ("fuel", "diesel", "injector")),
)


def family(case):
    text = " ".join(str(case.get(k) or "") for k in ("issue_text", "description", "notes", "report_text")).lower()
    return next((name for name, words in FAMILIES if any(w in text for w in words)), "")


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def on_board(case, day_of, is_report):
    return (is_report(case) and not case.get("board_hidden") and case.get("status") == "reported"
            and not case.get("closed_at") and (day_of(case.get("reported_at")) or "") >= BOARD_SINCE)


def board(cases, names, done_lanes):
    """How many cases stand in each lane, in the board's order. Cases without a lane are with their agent."""
    lanes, agents, unassigned, done, high = Counter(), 0, 0, 0, 0
    for case in cases:
        stage = str(case.get("board_stage") or "").strip().lower()
        if stage == "test":
            continue
        if stage in done_lanes:
            done += 1
            continue
        high += str(case.get("priority") or "").lower() in URGENT
        nobody = nobody_has(case)
        unassigned += nobody
        if stage in names:
            lanes[stage] += 1
        else:
            agents += not nobody
            lanes[""] += nobody
    rows = [{"id": "unassigned", "name": "Waiting for an agent", "count": lanes[""]}, {"id": "agents", "name": "With an agent", "count": agents}]
    rows += [{"id": stage, "name": name, "count": lanes[stage]} for stage, name in names.items() if stage not in done_lanes and stage != "test"]
    return {"open": sum(r["count"] for r in rows), "done": done, "unassigned": unassigned, "high": high, "lanes": rows}


def nobody_has(case):
    return not case.get("agent_id") and str(case.get("agent_name") or "").strip().lower() in NOBODY


def attention(cases, now, stamp, agent_name, done_lanes, limit=6):
    """Open cases that need someone, the most pressing reason first and the newest first within it."""
    found = []
    for case in cases:
        stage = str(case.get("board_stage") or "").strip().lower()
        if stage in done_lanes or stage == "test":
            continue
        since = stamp(case.get("reported_at") or case.get("opened_at"))
        if not since:
            continue
        age = max(0.0, (now - since).total_seconds() / 3600)
        touched = max((t for t in (since, stamp(case.get("updated_at"))) if t), default=since)
        quiet = max(0.0, (now - touched).total_seconds() / 3600)
        if str(case.get("priority") or "").lower() in URGENT:
            rank, reason, tone = 0, "High priority", "bad"
        elif nobody_has(case):
            rank, reason, tone = 1, "Nobody has it", "warn"
        elif not stage and quiet >= 24:
            rank, reason, tone = 2, "No news for a day", "warn"
        else:
            continue
        found.append((rank, age, {
            "id": str(case.get("id") or ""), "unit": str(case.get("unit_number") or "").strip(),
            "vehicle": str(case.get("vehicle_type") or "").lower(), "reason": reason, "tone": tone,
            "issue": " ".join(str(case.get("issue_text") or case.get("description") or "").split())[:160],
            "agent": "" if nobody_has(case) else agent_name(case), "age_hours": round(age, 1),
        }))
    # What came in during the last week goes before old cases nobody closed.
    found.sort(key=lambda row: (row[1] > 7 * 24, row[0], row[1]))
    return {"total": len(found), "week": sum(row[1] <= 7 * 24 for row in found), "items": [row[2] for row in found[:limit]]}


def week(cases, today, day):
    """The last seven days next to the seven before them."""
    starts = {offset: (today - timedelta(days=offset)).isoformat() for offset in (6, 7, 13)}
    empty = lambda: {"reported": 0, "resolved": 0, "missed": 0}
    now_, before = empty(), empty()
    days = {(today - timedelta(days=i)).isoformat(): empty() for i in range(6, -1, -1)}
    for case in cases:
        when = day(case)
        if not when or when < starts[13] or when > today.isoformat():
            continue
        kind = "resolved" if str(case.get("status") or "").lower() in CLOSED else "missed" if case.get("status") == "missed" else ""
        target = now_ if when >= starts[6] else before
        for box in (target, days.get(when)):
            if box is not None:
                box["reported"] += 1
                if kind:
                    box[kind] += 1
    return {**now_, "before": before, "days": [{"day": key, **value} for key, value in days.items()]}


def findings(cases, today, day):
    """Patterns worth a look. Only counted facts, never a guess about the cause."""
    recent_from, before_from = (today - timedelta(days=13)).isoformat(), (today - timedelta(days=27)).isoformat()
    recent, earlier, units = Counter(), Counter(), {}
    by_unit = {}
    for case in cases:
        when, unit = day(case), str(case.get("unit_number") or "").strip()
        if not when or when > today.isoformat():
            continue
        kind = family(case) if when >= before_from or unit else ""
        if when >= recent_from:
            recent[kind] += 1
            units.setdefault(kind, set()).add(unit)
        elif when >= before_from:
            earlier[kind] += 1
        if unit:
            by_unit.setdefault(unit, []).append((when, kind, case))
    out = []
    rising = sorted(((n - earlier[k], n, k) for k, n in recent.items() if k and n >= 3 and n >= earlier[k] + 2 and n >= earlier[k] * 1.5), reverse=True)
    for _, count, kind in rising[:1]:
        out.append({"kind": "rising", "title": f"More {kind} problems",
                    "text": f"{plural(count, 'case')} in the last 14 days on {plural(len(units[kind] - {''}), 'unit')}. The 14 days before had {earlier[kind]}.",
                    "ask": f"Which units had {kind} problems in the last 14 days, and what fixed them?"})
    again, often = [], []
    month_from = (today - timedelta(days=29)).isoformat()
    for unit, rows in by_unit.items():
        rows.sort(key=lambda row: row[0])
        lately = [r for r in rows if r[0] >= month_from]
        if len(lately) >= 3:
            often.append((len(lately), lately[-1][0], unit))
        for i, (when, kind, case) in enumerate(rows):
            if not kind or when < recent_from or str(case.get("status") or "").lower() in CLOSED:
                continue
            fixed = [r for r in rows[:i] if r[1] == kind and str(r[2].get("status") or "").lower() in CLOSED]
            if fixed:
                gap = (today.fromisoformat(when) - today.fromisoformat(fixed[-1][0])).days
                if gap <= 30:
                    again.append((when, unit, kind, gap, str(case.get("id") or "")))
    for when, unit, kind, gap, cid in sorted(again, reverse=True)[:2]:
        after = "the same day" if gap == 0 else "a day later" if gap == 1 else f"{gap} days later"
        out.append({"kind": "again", "title": f"Unit {unit} is back", "case_id": cid,
                    "text": f"A new {kind} case came in {after}, after one like it was closed."})
    for count, _, unit in sorted(often, reverse=True)[:1]:
        out.append({"kind": "often", "title": f"Unit {unit} keeps coming in", "unit": unit, "text": f"{count} cases in the last 30 days."})
    return out[:4]
