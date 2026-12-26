"""Report aggregation, AI drafts and full-fidelity CSV exports."""
import csv
import io
import json
import re
from collections import Counter
from flask import Response, jsonify, request, session
from backend.core.agent_identity import saved_name
from backend.core.report_narrative import _clean_report_str, _pdf_esc, _build_deterministic_report_narrative


def top_units_for(cases, limit):
    counts = Counter((c["unit_number"].strip(), c["vehicle_type"].strip().lower()) for c in cases if c["unit_number"].strip())
    return [{"unit":u, "vtype":vt, "count":n} for (u,vt),n in counts.most_common(limit)]


def register_report(app, logger, DataUnavailable, load_report_cases, valid_date, top_units_for,
                    today_str, week_start_str, month_start_str, case_local_date, fmt_secs,
                    serialize_case, chicago_now, *, viewer=lambda: session.get("user"), agent_person=saved_name):
    def _compute_report_data(period="today", date_from="", date_to=""):
        period = (period or "today").strip().lower()
        date_from = (date_from or "").strip()
        date_to = (date_to or "").strip()
        if period == "custom":
            date_to = date_to or today_str()
            if not valid_date(date_from) or not valid_date(date_to) or date_from > date_to:
                return None, ("Choose a valid start and end date in order.", 400)
        lower = upper = None
        if period == "today":
            lower = upper = today_str()
            label = "Today, " + chicago_now().strftime("%B %d, %Y")
        elif period == "week":
            lower = week_start_str()
            label = "This Week (" + lower + " to " + today_str() + ")"
        elif period == "month":
            lower = month_start_str()
            label = "This Month (" + chicago_now().strftime("%B %Y") + ")"
        elif period == "custom" and date_from:
            lower, upper = date_from, date_to
            label = f"{lower} to {upper}"
        else:
            label = "All Time"

        candidates = load_report_cases(lower, upper)
        if lower and upper:
            cases = [case for case in candidates if lower <= case_local_date(case) <= upper]
        elif lower:
            cases = [case for case in candidates if case_local_date(case) >= lower]
        else:
            cases = list(candidates)
        total = len(cases)
        done = sum(1 for c in cases if c.get("status") == "done")
        missed = [c for c in cases if c.get("status") == "missed"]
        rt = [c["response_secs"] for c in cases if c.get("response_secs") is not None]
        avg = int(sum(rt) / len(rt)) if rt else 0
        agent_counts = Counter(agent_person(c)[2] for c in cases if c.get("agent_name") and c.get("status") in ("assigned", "reported", "done"))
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


    @app.route("/api/report")
    def api_report():
        if not viewer():
            return jsonify({"error": "unauthorized"}), 401
        try:
            data, err = _compute_report_data(
                request.args.get("period", "today"),
                request.args.get("from", ""),
                request.args.get("to", ""),
            )
            if err:
                return jsonify({"error": err[0]}), err[1]
            return jsonify(data)
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_report error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500

    return _compute_report_data, api_report


def register(app, logger, DataUnavailable, load_cases, valid_date, top_units_for, csv_cell, today_str, week_start_str, month_start_str, case_local_date, fmt_secs, serialize_case, chicago_now, ai_configured, _cf_ai, *, load_report_cases=None, export_cases=None, viewer=lambda:session.get('user'), agent_person=saved_name):
    _compute_report_data, api_report = register_report(
        app, logger, DataUnavailable, load_report_cases or (lambda lower, upper: load_cases()), valid_date, top_units_for,
        today_str, week_start_str, month_start_str, case_local_date, fmt_secs, serialize_case, chicago_now, viewer=viewer, agent_person=agent_person,
    )

    @app.route("/api/report/ai-draft", methods=["POST"])
    def api_report_ai_draft():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        try:
            body = request.get_json(silent=True) or {}
            period = body.get("period", "today")
            date_from = body.get("from", "")
            date_to = body.get("to", "")
            tone = "detailed" if str(body.get("tone", "")).lower() == "detailed" else "executive"
            focus = _clean_report_str(body.get("focus", ""))[:180]
            raw_secs = body.get("sections") or ["summary", "agents", "groups", "vtype", "units", "missed"]
            selected = [s for s in raw_secs if s in ("summary", "agents", "groups", "vtype", "units", "missed")]

            data, err = _compute_report_data(period, date_from, date_to)
            if err:
                return jsonify({"error": err[0]}), err[1]

            fallback = _build_deterministic_report_narrative(data, selected, tone=tone, focus=focus)
            if not ai_configured():
                return jsonify({"data": data, "narrative": fallback})

            compact_stats = {
                "period": data.get("label"),
                "total_cases": data.get("total"),
                "resolved": data.get("done"),
                "open": data.get("open"),
                "assigned": data.get("assigned"),
                "missed_sla": data.get("missed"),
                "resolution_rate_pct": data.get("rate"),
                "avg_response": data.get("avg_resp"),
                "top_agents": (data.get("leaderboard") or [])[:6],
                "top_groups": (data.get("top_groups") or [])[:5],
                "equipment": {
                    k: {"total": v.get("total", 0), "top_issues": (v.get("top_issues") or [])[:3]}
                    for k, v in (data.get("by_vtype") or {}).items()
                },
                "repeat_units": (data.get("top_units") or [])[:6],
                "open_alerts_sample": [
                    {"driver": c.get("driver"), "group": c.get("group"), "opened": c.get("opened")}
                    for c in (data.get("missed_cases") or [])[:5]
                ],
                "requested_sections": selected,
                "tone": tone,
                "user_focus": focus,
            }
            sys_prompt = (
                "You are a senior fleet operations analyst writing an official Kurtex Fleet Operations management report. "
                "Write clear, formal, boardroom-ready prose strictly grounded in the provided JSON telemetry. "
                "Never invent units, numbers, or facts. Use clean plain English (no markdown bold, no emojis). "
                "Return ONLY valid JSON with these exact keys:\n"
                '{"headline":"short formal title","executive_summary":["paragraph 1","paragraph 2"],'
                '"key_takeaways":["bullet 1","bullet 2","bullet 3"],'
                '"workload_narrative":"1 concise paragraph on operator and dispatch group workload",'
                '"equipment_narrative":"1 concise paragraph on truck/trailer/reefer patterns",'
                '"risk_recommendations":["action 1","action 2","action 3"]}'
            )
            user_msg = (
                f"Style: {'concise executive brief' if tone == 'executive' else 'detailed operational analysis'}.\n"
                + (f"Special focus requested by manager: {focus}\n" if focus else "")
                + "Live telemetry JSON:\n"
                + json.dumps(compact_stats, ensure_ascii=True)
            )
            try:
                raw_ai = _cf_ai(
                    [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_msg}],
                    max_tokens=750,
                    temperature=0.2,
                )
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_ai or "").strip())
                m = re.search(r"\{[\s\S]*\}", cleaned)
                parsed = json.loads(m.group(0) if m else cleaned)
                if isinstance(parsed, dict) and parsed.get("executive_summary"):
                    narrative = {
                        "headline": _clean_report_str(parsed.get("headline") or fallback["headline"])[:90],
                        "executive_summary": [
                            _clean_report_str(p) for p in (parsed.get("executive_summary") if isinstance(parsed.get("executive_summary"), list) else [parsed.get("executive_summary")])
                            if _clean_report_str(p)
                        ][:3] or fallback["executive_summary"],
                        "key_takeaways": [
                            _clean_report_str(b) for b in (parsed.get("key_takeaways") or [])
                            if _clean_report_str(b)
                        ][:4] or fallback["key_takeaways"],
                        "workload_narrative": _clean_report_str(parsed.get("workload_narrative") or fallback["workload_narrative"]),
                        "equipment_narrative": _clean_report_str(parsed.get("equipment_narrative") or fallback["equipment_narrative"]),
                        "risk_recommendations": [
                            _clean_report_str(r) for r in (parsed.get("risk_recommendations") or [])
                            if _clean_report_str(r)
                        ][:4] or fallback["risk_recommendations"],
                        "source": "ai",
                    }
                    return jsonify({"data": data, "narrative": narrative})
            except Exception as ai_err:
                logger.warning("AI report draft fallback triggered: %s", ai_err)

            return jsonify({"data": data, "narrative": fallback})
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_report_ai_draft error: {e}")
            return jsonify({"error": "Unable to draft report."}), 500


    @app.route("/api/export")
    def api_export():
        """Full-fidelity case export. Includes report fields available to authorized clients.

        Nested report/media data is JSON-encoded in a cell instead of silently dropped.
        """
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        cases = (export_cases or load_cases)()
        preferred=["id","driver_name","driver_username","group_name","agent_name","agent_username","status",
          "opened_at","assigned_at","closed_at","response_secs","resolution_secs","description","notes",
          "vehicle_type","unit_number","report_driver","issue_text","load_type","location","priority",
          "pickup","delivery","comments","setpoint","current_temp","temp_recorder","part_number","resolution","solution",
          "close_notes","closing_notes","resolution_notes","parts_replaced","replaced_parts",
          "replaced_part_numbers","parts_recorded_at","report_text","report_data","media","report_msg_id"]
        discovered=set()
        for c in cases: discovered.update(c.keys() - {"telegram_report_receipts"})
        fields=[x for x in preferred if x in discovered]
        fields += sorted(x for x in discovered if x not in fields)
        out=io.StringIO();w=csv.writer(out);w.writerow(fields)
        for c in sorted(cases,key=lambda x:x.get("opened_at","") or "",reverse=True):
            row=[]
            for key in fields:
                value=c.get(key,"")
                if isinstance(value,(dict,list)):value=json.dumps(value,ensure_ascii=False,default=str)
                row.append(csv_cell(value))
            w.writerow(row)
        out.seek(0);today=chicago_now().strftime("%Y-%m-%d")
        return Response(out.getvalue(),mimetype="text/csv",headers={"Content-Disposition":f"attachment; filename=kurtex-full-{today}.csv"})

    return (_compute_report_data, api_report, api_report_ai_draft, api_export,)
