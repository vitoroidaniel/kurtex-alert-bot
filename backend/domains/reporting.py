"""Report calculations and deterministic narrative generation.

The caller supplies case loading and existing date/serialization policies.
No Flask, Telegram, database connection or environment configuration here.
"""
from collections import Counter
import re
from backend.core.app_time import chicago_now

def compute_report_data(period="today", date_from="", date_to="", *, load_cases,
                        today_str, week_start_str, month_start_str, valid_date,
                        case_local_date, top_units_for, fmt_secs, serialize_case):
    period = (period or "today").strip().lower()
    date_from = (date_from or "").strip()
    date_to = (date_to or "").strip()
    if period == "custom":
        date_to = date_to or today_str()
        if not valid_date(date_from) or not valid_date(date_to) or date_from > date_to:
            return None, ("Choose a valid start and end date in order.", 400)
    cases = load_cases()
    if period == "today":
        label = "Today, " + chicago_now().strftime("%B %d, %Y")
        cases = [c for c in cases if case_local_date(c) == today_str()]
    elif period == "week":
        label = "This Week (" + week_start_str() + " to " + today_str() + ")"
        cases = [c for c in cases if case_local_date(c) >= week_start_str()]
    elif period == "month":
        label = "This Month (" + chicago_now().strftime("%B %Y") + ")"
        cases = [c for c in cases if case_local_date(c) >= month_start_str()]
    elif period == "custom" and date_from:
        dt = date_to or today_str()
        label = f"{date_from} to {dt}"
        cases = [c for c in cases if date_from <= case_local_date(c) <= dt]
    else:
        label = "All Time"
    total = len(cases)
    done = sum(1 for c in cases if c.get("status") == "done")
    missed = [c for c in cases if c.get("status") == "missed"]
    rt = [c["response_secs"] for c in cases if c.get("response_secs") is not None]
    avg = int(sum(rt) / len(rt)) if rt else 0
    agent_counts = Counter(c["agent_name"] for c in cases if c.get("agent_name") and c.get("status") in ("assigned", "reported", "done"))
    group_counts = Counter(c.get("group_name", "Unknown") for c in cases)

    by_vtype = {}
    for vt in ("truck", "trailer", "reefer"):
        vt_cases = [c for c in cases if (c.get("vehicle_type") or "").lower() == vt]
        issue_counts = Counter(
            (c.get("issue_text") or c.get("description") or "Unspecified issue").strip()
            for c in vt_cases
            if (c.get("issue_text") or c.get("description"))
        )
        by_vtype[vt] = {
            "total": len(vt_cases),
            "top_issues": [{"issue": i, "count": n} for i, n in issue_counts.most_common(5)],
        }

    top_units = top_units_for(cases, 10)
    return {
        "label": label,
        "total": total,
        "done": done,
        "missed": len(missed),
        "assigned": sum(1 for c in cases if c.get("status") in ("assigned", "reported", "done")),
        "open": sum(1 for c in cases if c.get("status") == "open"),
        "avg_resp": fmt_secs(avg),
        "rate": round(done / total * 100) if total else 0,
        "leaderboard": [{"name": n, "count": v} for n, v in agent_counts.most_common(10)],
        "top_groups": [{"name": n, "count": v} for n, v in group_counts.most_common(6)],
        "missed_cases": [serialize_case(c) for c in missed[:20]],
        "by_vtype": by_vtype,
        "top_units": top_units,
    }, None


def _clean_report_str(val):
    s = str(val if val is not None else "")
    s = (
        s.replace("\u2014", " - ")
        .replace("\u2013", " - ")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2026", "...")
        .replace("\u00b7", " | ")
        .replace("\u2022", "-")
    )
    # Strip control chars and non-BMP emojis that Helvetica cannot render
    s = "".join(ch for ch in s if (32 <= ord(ch) <= 126) or (160 <= ord(ch) <= 255))
    return re.sub(r"\s+", " ", s).strip()


def _pdf_esc(val):
    from xml.sax.saxutils import escape as _xml_escape
    return _xml_escape(_clean_report_str(val))


def _build_deterministic_report_narrative(data, selected, tone="executive", focus=""):
    total = int(data.get("total") or 0)
    done = int(data.get("done") or 0)
    open_cnt = int(data.get("open") or 0)
    missed_cnt = int(data.get("missed") or 0)
    assigned = int(data.get("assigned") or 0)
    rate = int(data.get("rate") or 0)
    label = _clean_report_str(data.get("label") or "Selected Period")
    agents = data.get("leaderboard") or []
    groups = data.get("top_groups") or []
    units = data.get("top_units") or []
    by_vt = data.get("by_vtype") or {}

    headline = "Fleet Maintenance & Operations Brief" if tone == "executive" else "Detailed Fleet Maintenance Report"
    if total == 0:
        p1 = f"No maintenance incidents were recorded during {label}. Fleet operations remained clear of logged repair escalations across monitored dispatch channels."
        p2 = "Continue routine preventive inspections and shift monitoring to maintain zero-backlog readiness."
    else:
        status_note = (
            "Resolution throughput is on target with minimal open backlog."
            if rate >= 80
            else ("Resolution progress is moderate and requires active follow-up on open tickets." if rate >= 55 else "A significant portion of logged cases remains unresolved and requires immediate dispatch prioritization.")
        )
        p1 = (
            f"During {label}, Kurtex Fleet Operations logged {total} maintenance "
            f"{'incident' if total == 1 else 'incidents'}, of which {done} {'has' if done == 1 else 'have'} been resolved "
            f"({rate}% closure rate) and {open_cnt} remain actively open. {assigned} cases were assigned to maintenance operators."
        )
        p2 = f"{status_note}"
        if missed_cnt > 0:
            p2 += f" Additionally, {missed_cnt} {'case has' if missed_cnt == 1 else 'cases have'} breached SLA windows and require supervisor review."
        elif focus:
            p2 += f" Report scope emphasizes: {_clean_report_str(focus)}."

    takeaways = []
    if total > 0:
        takeaways.append(f"Closure performance stands at {rate}% ({done} of {total} cases resolved, {open_cnt} open).")
    if agents:
        lead = agents[0]
        takeaways.append(f"Top operator volume led by {_clean_report_str(lead.get('name'))} with {lead.get('count', 0)} handled cases across {len(agents)} active team members.")
    if groups:
        top_g = groups[0]
        takeaways.append(f"Highest dispatch group demand came from {_clean_report_str(top_g.get('name'))} ({top_g.get('count', 0)} cases).")
    if units:
        top_u = units[0]
        takeaways.append(f"Unit {_clean_report_str(top_u.get('unit'))} ({_clean_report_str(top_u.get('vtype') or 'Fleet').title()}) led repeat activity with {top_u.get('count', 0)} reports.")
    if not takeaways:
        takeaways.append("No active maintenance exceptions detected in this timeframe.")

    workload_nar = ""
    if agents or groups:
        parts = []
        if agents:
            parts.append(f"{len(agents)} operators handled active maintenance workload, led by {_clean_report_str(agents[0].get('name'))} ({agents[0].get('count', 0)} cases).")
        if groups:
            parts.append(f"Across dispatch groups, {_clean_report_str(groups[0].get('name'))} generated the largest share of requests ({groups[0].get('count', 0)} cases).")
        workload_nar = " ".join(parts)

    equip_parts = []
    for vt, lbl in (("truck", "Trucks"), ("trailer", "Trailers"), ("reefer", "Reefers")):
        blk = by_vt.get(vt) or {}
        if blk.get("total"):
            top_i = (blk.get("top_issues") or [{}])[0].get("issue", "")
            equip_parts.append(f"{lbl} accounted for {blk['total']} reports" + (f" (most frequent: {_clean_report_str(top_i)})" if top_i else ""))
    equipment_nar = ("; ".join(equip_parts) + ".") if equip_parts else "No equipment-specific fault concentrations were recorded for this period."

    recs = []
    if missed_cnt > 0:
        recs.append(f"Escalate and close the {missed_cnt} overdue/missed SLA {'case' if missed_cnt == 1 else 'cases'} during the current shift handover.")
    if units and int(units[0].get("count") or 0) >= 2:
        recs.append(f"Schedule root-cause shop inspection for Unit {_clean_report_str(units[0].get('unit'))} to prevent repeat roadside breakdowns.")
    if open_cnt > 0:
        recs.append(f"Verify technician ETAs and parts availability on the {open_cnt} open maintenance {'case' if open_cnt == 1 else 'cases'}.")
    if not recs:
        recs.append("Maintain standard preventive maintenance cadence and keep shift handovers current.")

    return {
        "headline": headline,
        "executive_summary": [p1, p2],
        "key_takeaways": takeaways[:4],
        "workload_narrative": workload_nar,
        "equipment_narrative": equipment_nar,
        "risk_recommendations": recs[:3],
        "source": "deterministic",
    }
