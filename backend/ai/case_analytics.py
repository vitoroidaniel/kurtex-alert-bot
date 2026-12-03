"""ai analytics: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import re
from collections import Counter
from backend.ai.maintenance_ai import ranked_cases
from backend.core.test_case_rules import is_test_group_name


def register_ai_analytics(*,
    fmt_dt,
    is_testing,
    is_history_test_case,
    load_cases,
    _ai_clip,
):
    def _sanitize_md_text(value):
        text = str(value or "").replace("`", "'").replace("**", "").strip()
        return re.sub(r"\s+", " ", text).strip()


    def _clean_ai_issue_text(c):
        raw_issue = _sanitize_md_text(c.get("issue_text") or "")
        if raw_issue and raw_issue.lower() != "#repairs":
            return raw_issue
        rep_data = c.get("report_data") if isinstance(c.get("report_data"), dict) else {}
        for k in ("issue", "problem", "symptom", "description"):
            val = _sanitize_md_text(rep_data.get(k) or "")
            if val and val.lower() != "#repairs":
                return val
        desc = _sanitize_md_text(re.sub(r"(?i)^#repairs\b[\s:,-]*", "", str(c.get("description") or "").strip()))
        if desc and desc.lower() != "#repairs":
            return desc
        loc = _sanitize_md_text(c.get("location") or "")
        return loc or "Maintenance report"


    def _clean_ai_notes_text(c):
        notes = _sanitize_md_text(c.get("notes") or "")
        if notes.lower() in ("case reported", "reported", "—", "-", "none", "n/a"):
            return ""
        return notes


    def _is_fleet_recent_candidate(c):
        if is_history_test_case(c):
            return False
        if is_test_group_name(c.get("group_name") or c.get("group") or ""):
            return False
        if not str(c.get("unit_number") or "").strip():
            return False
        return True


    def _ai_case_record(c):
        opened_iso = str(c.get("opened_at") or "").strip()
        closed_iso = str(c.get("closed_at") or "").strip()
        opened_fmt = fmt_dt(opened_iso) if opened_iso else ""
        if opened_fmt in ("—", "-"):
            opened_fmt = opened_iso[:16]
        closed_fmt = fmt_dt(closed_iso) if closed_iso else ""
        if closed_fmt in ("—", "-"):
            closed_fmt = ""
        return {
          "id":c.get("id") or "",
          "driver":_sanitize_md_text(c.get("report_driver") or c.get("driver_name") or ""),
          "group":_sanitize_md_text(c.get("group_name") or c.get("group") or ""),
          "unit":_sanitize_md_text(c.get("unit_number") or ""),
          "type":(c.get("vehicle_type") or "").lower(),
          "issue":_clean_ai_issue_text(c),
          "description":_sanitize_md_text(re.sub(r"(?i)^#repairs\b[\s:,-]*", "", str(c.get("description") or "").strip())),
          "notes":_clean_ai_notes_text(c),
          "agent":_sanitize_md_text(c.get("agent_name") or ""),
          "solved_by":_sanitize_md_text(c.get("closed_by_name") or c.get("closed_by") or c.get("resolved_by") or ""),
          "resolution":_sanitize_md_text(c.get("resolution") or c.get("solution") or c.get("close_notes") or c.get("closing_notes") or c.get("resolution_notes") or ""),
          "shop":_sanitize_md_text(c.get("shop_info") or ""),
          "amount":_sanitize_md_text(c.get("amount") or c.get("repair_amount") or ""),
          "priority":str(c.get("priority") or "").strip().lower(),
          "board_stage":str(c.get("board_stage") or "").strip(),
          "board_hidden":bool(c.get("board_hidden")),
          "status":str(c.get("status") or "").strip(),
          "opened":opened_fmt,
          "opened_raw":opened_iso,
          "closed":closed_fmt
        }


    def _parse_case_amount_usd(raw):
        """Extract a positive USD cost float from messy dispatch/repair strings."""
        text = str(raw or "").strip()
        if not text or re.match(r"^\d{4}-\d{2}(?:-\d{2})?$", text):
            return None
        # Strip dates so timestamps inside strings do not look like huge costs
        cleaned = re.sub(r"\b\d{4}-\d{1,2}-\d{1,2}\b", " ", text)
        m = re.search(r"\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?", cleaned)
        if not m:
            return None
        try:
            val = float(m.group(1).replace(",", "") + ("." + m.group(2) if m.group(2) else ""))
        except (TypeError, ValueError):
            return None
        if val <= 0 or val > 250000:
            return None
        return round(val, 2)


    def _compute_ai_fleet_analytics(cases):
        """Aggregate breakdown frequency, spend tiers (<$500 / $500+), and shops over verified non-test cases."""
        pool = [
            c for c in (cases or [])
            if isinstance(c, dict)
            and not is_testing(c)
            and not is_history_test_case(c)
            and not is_test_group_name(c.get("group_name") or c.get("group") or "")
        ]
        active_statuses = {"open", "assigned", "reported", "missed"}
        unit_stats = {}
        shop_stats = {}
        priced = []
        vtype_counts = Counter()
        active_count = 0
        closed_count = 0
        for c in pool:
            r = _ai_case_record(c)
            st = (r.get("status") or "open").lower()
            is_act = (st in active_statuses) and not r.get("board_hidden")
            if is_act:
                active_count += 1
            elif st == "done":
                closed_count += 1
            vt = r.get("type") or "other"
            if vt in ("truck", "trailer", "reefer"):
                vtype_counts[vt] += 1
            else:
                vtype_counts["other"] += 1
            unit = str(r.get("unit") or "").strip()
            amt_usd = _parse_case_amount_usd(r.get("amount"))
            if unit:
                key = (unit.upper(), vt)
                st_u = unit_stats.setdefault(key, {
                    "unit": unit.upper(),
                    "vtype": vt,
                    "count": 0,
                    "active_count": 0,
                    "spend": 0.0,
                    "priced_count": 0,
                    "latest_opened": "",
                    "latest_issue": "",
                })
                st_u["count"] += 1
                if is_act:
                    st_u["active_count"] += 1
                if amt_usd is not None:
                    st_u["spend"] = round(st_u["spend"] + amt_usd, 2)
                    st_u["priced_count"] += 1
                op = r.get("opened_raw") or ""
                if op >= st_u["latest_opened"]:
                    st_u["latest_opened"] = op
                    st_u["latest_issue"] = _ai_clip(r.get("issue") or r.get("description") or "", 120)
            if amt_usd is not None:
                priced.append({
                    "cost": amt_usd,
                    "unit": unit.upper() if unit else "—",
                    "vtype": vt,
                    "issue": _ai_clip(r.get("issue") or r.get("description") or "Maintenance repair", 140),
                    "shop": _ai_clip(r.get("shop") or "", 80),
                    "status": st,
                    "is_active": is_act,
                    "opened": r.get("opened") or "",
                    "opened_raw": r.get("opened_raw") or "",
                    "priority": r.get("priority") or "",
                })
            shop = str(r.get("shop") or "").strip()
            if shop:
                s_key = shop.lower()
                sh = shop_stats.setdefault(s_key, {"shop": shop, "count": 0, "spend": 0.0})
                sh["count"] += 1
                if amt_usd is not None:
                    sh["spend"] = round(sh["spend"] + amt_usd, 2)

        all_units = sorted(unit_stats.values(), key=lambda x: (-x["count"], -x["active_count"], -x["spend"], x["unit"]))
        top_trucks = [u for u in all_units if u["vtype"] == "truck"][:10]
        if not top_trucks:
            # Fallback if legacy records lack explicit vehicle_type
            top_trucks = [u for u in all_units if not re.match(r"^(?:R|RT|TR)\d", u["unit"], re.I)][:10]
        top_trailers = [u for u in all_units if u["vtype"] == "trailer"][:8]
        top_reefers = [u for u in all_units if u["vtype"] == "reefer"][:8]
        priced_by_cost = sorted(priced, key=lambda x: (-x["cost"], x["opened_raw"]))
        priced_recent = sorted(priced, key=lambda x: (x["opened_raw"], x["cost"]), reverse=True)
        under_500 = [p for p in priced_recent if p["cost"] < 500.0]
        over_500 = [p for p in priced_by_cost if p["cost"] >= 500.0]
        total_spend = round(sum(p["cost"] for p in priced), 2)
        return {
            "total_cases": len(pool),
            "active_cases": active_count,
            "closed_cases": closed_count,
            "by_vehicle_type": dict(vtype_counts),
            "top_all_units": all_units[:10],
            "top_trucks": top_trucks,
            "top_trailers": top_trailers,
            "top_reefers": top_reefers,
            "priced_cases": priced_by_cost,
            "priced_count": len(priced),
            "total_spend_usd": total_spend,
            "avg_spend_usd": round(total_spend / len(priced), 2) if priced else 0.0,
            "under_500_count": len(under_500),
            "under_500_spend_usd": round(sum(p["cost"] for p in under_500), 2),
            "over_500_count": len(over_500),
            "over_500_spend_usd": round(sum(p["cost"] for p in over_500), 2),
            "top_shops": sorted(shop_stats.values(), key=lambda x: (-x["spend"], -x["count"], x["shop"]))[:8],
        }

    def _ai_problem_family(text):
        """Classify broad maintenance system so lexical overlap cannot mix unrelated failures."""
        t=" "+str(text or "").lower()+" "
        groups=[
          ("tire_wheel", ("tire","tyre","flat tire","wheel leak","rim","bead leak","tire air","puncture")),
          ("pneumatic_air", ("air leak","air line","gladhand","glad hand","air hose","air fitting","air pressure","air tank","air dryer","brake chamber","air bag","airbag","o-ring","o ring")),
          ("coolant", ("coolant","antifreeze","radiator","coolant leak","water pump")),
          ("refrigeration", ("refrigerant","freon","reefer","thermo king","carrier unit","evaporator","condenser","setpoint")),
          ("fuel", ("fuel leak","diesel leak","fuel line","fuel filter","injector")),
          ("oil", ("oil leak","engine oil","gear oil","hydraulic oil")),
          ("electrical", ("battery","alternator","voltage","wiring","wire","connector","fuse","relay","electrical","no power")),
          ("brake", ("brake","brakes","caliper","rotor","brake pad","slack adjuster")),
          ("engine", ("engine","motor","turbo","boost","def","scr","dpf","check engine","spn","fmi")),
        ]
        scores=[]
        for name,words in groups:
            score=sum(3 if (" "+w+" ") in t else 1 for w in words if w in t)
            if score:scores.append((score,name))
        return max(scores)[1] if scores else "general"

    def _ai_case_search_text(c):
        r=_ai_case_record(c)
        return " ".join(str(r.get(k) or "") for k in ("type","issue","description","notes","resolution"))

    def _ai_relevant_cases(query,cases,limit=8):
        """Retrieve history, then enforce subsystem compatibility before exposing it to the model/UI."""
        qfam=_ai_problem_family(query)
        ranked=ranked_cases(query,cases,max(limit*5,30))
        compatible=[]; fallback=[]
        for c in ranked:
            cfam=_ai_problem_family(_ai_case_search_text(c))
            if qfam=="general" or cfam==qfam:
                compatible.append(c)
            elif cfam=="general":
                fallback.append(c)
        # General/underspecified records can support a query, but never displace explicit same-system matches.
        return (compatible+fallback)[:limit]

    def _ai_similar_case_cards(query,limit=5):
        """Case summaries and stable links for the signed-in assistant."""
        cases=[c for c in load_cases() if not is_testing(c)]
        out=[]
        for c in _ai_relevant_cases(query,cases,limit):
            r=_ai_case_record(c)
            vehicle=(r.get("type") or "").strip().lower()
            unit=(r.get("unit") or "").strip()
            out.append({
                "case_id": str(c.get("id") or c.get("full_id") or ""),
                "reported_by":" / ".join(x for x in (r.get("driver"),r.get("group")) if x),
                "driver":r.get("driver") or "",
                "group":r.get("group") or "",
                "vehicle":vehicle,
                "unit":unit,
                "issue":_ai_clip(r.get("issue") or r.get("description"),420),
                "notes":_ai_clip(r.get("notes"),520),
                "solved_by":r.get("solved_by") or "",
                "resolution":_ai_clip(r.get("resolution"),650),
                "status":r.get("status") or "",
                "opened":r.get("opened") or "",
                "closed":r.get("closed") or ""
            })
        return [{k:v for k,v in x.items() if v not in ("",None,[])} for x in out]

    return (
        _sanitize_md_text,
        _clean_ai_issue_text,
        _clean_ai_notes_text,
        _is_fleet_recent_candidate,
        _ai_case_record,
        _parse_case_amount_usd,
        _compute_ai_fleet_analytics,
        _ai_problem_family,
        _ai_case_search_text,
        _ai_relevant_cases,
        _ai_similar_case_cards,
    )
