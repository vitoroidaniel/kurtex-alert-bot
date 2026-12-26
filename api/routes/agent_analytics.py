"""Agent profile analytics with explicit data dependencies."""
from flask import jsonify,request,session
from backend.core.operational_analytics import norm_uname,matches_agent,duplicate_user_names
from backend.core.case_presentation import case_local_date,fmt_secs
from backend.core.app_time import today_str,week_start_str,month_start_str

def register(app,logger,DataUnavailable,load_cases,user_list,allowed,serialize_case):
    @app.route("/api/agent")
    def api_agent():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        agent_name = request.args.get("name","").strip()
        agent_uname = norm_uname(request.args.get("username",""))
        if not agent_name: return jsonify({"error":"no name"}), 400
        period = request.args.get("period","all").strip().lower()
        try:
            offset = max(0, int(request.args.get("offset", 0)))
        except (TypeError, ValueError):
            offset = 0
        try:
            limit = max(1, min(int(request.args.get("limit", 15)), 100))
        except (TypeError, ValueError):
            limit = 15
        try:
            dup_names = duplicate_user_names(user_list())
            cases = [c for c in load_cases() if matches_agent(c, {"id":request.args.get("id"), "name":agent_name, "username":agent_uname}, duplicate_names=dup_names)]
            total  = len(cases)
            done   = sum(1 for c in cases if c.get("status") == "done")
            missed = sum(1 for c in cases if c.get("status") == "missed")
            rt     = [c["response_secs"] for c in cases if c.get("response_secs") is not None]
            avg    = int(sum(rt)/len(rt)) if rt else 0

            if period == "today":
                bound = today_str()
                period_cases = [c for c in cases if case_local_date(c) == bound]
            elif period == "week":
                bound = week_start_str()
                period_cases = [c for c in cases if case_local_date(c) >= bound]
            elif period == "month":
                bound = month_start_str()
                period_cases = [c for c in cases if case_local_date(c) >= bound]
            else:
                period = "all"
                period_cases = cases

            period_total  = len(period_cases)
            period_done   = sum(1 for c in period_cases if c.get("status") == "done")
            period_missed = sum(1 for c in period_cases if c.get("status") == "missed")
            status_filter = request.args.get("status", "").strip().lower()
            query = request.args.get("search", "").strip().lower()
            if status_filter == "active":
                period_cases = [c for c in period_cases if c.get("status") in ("open", "assigned", "reported")]
            elif status_filter:
                period_cases = [c for c in period_cases if c.get("status") == status_filter]
            if query:
                period_cases = [c for c in period_cases if query in " ".join(str(c.get(k) or "") for k in ("unit_number", "issue_text", "description", "report_driver", "driver_name", "location")).lower()]
            period_cases.sort(key=lambda c: c.get("opened_at", ""), reverse=request.args.get("sort") != "oldest")
            filtered_total = len(period_cases)
            page = period_cases[offset:offset+limit]

            return jsonify({
                "name": agent_name, "total": total, "done": done, "missed": missed,
                "avg_resp": fmt_secs(avg), "rate": round(done/total*100) if total else 0,
                "active": sum(1 for c in cases if c.get("status") in ("open", "assigned", "reported")),
                "filtered_total": filtered_total,
                "period": period,
                "period_stats": {
                    "total": period_total, "done": period_done, "missed": period_missed,
                    "rate": round(period_done/period_total*100) if period_total else 0,
                },
                "cases": [serialize_case(c) for c in page],
                "offset": offset, "limit": limit,
                "has_more": offset + limit < filtered_total,
            })
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_agent error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500


    @app.route("/api/agents")
    def api_agents():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if "agents" not in allowed():
            return jsonify({"error":"forbidden"}), 403
        try:
            cases = load_cases()
            users = []
            all_users = []
            try:
                all_users = user_list()
                users = [u for u in all_users if (u.get("role") or "") in ("agent","super_admin","developer")]
            except Exception as e:
                logger.error(f"user_store error: {e}")
            dup_names = duplicate_user_names(all_users)
            if not users:
                seen = {}
                for c in cases:
                    name = (c.get("agent_name") or "").strip()
                    if name and name not in seen:
                        seen[name] = {"name": name, "username": c.get("agent_username",""), "role": "agent"}
                users = list(seen.values())
            result = []
            for u in users:
                name = (u.get("name") or "").strip()
                if not name: continue
                uname = norm_uname(u.get("username"))
                agent_cases = [c for c in cases if matches_agent(c, u, duplicate_names=dup_names)]
                total  = len(agent_cases)
                done   = sum(1 for c in agent_cases if c.get("status") == "done")
                missed = sum(1 for c in agent_cases if c.get("status") == "missed")
                rt     = [c["response_secs"] for c in agent_cases if c.get("response_secs") is not None]
                avg    = int(sum(rt)/len(rt)) if rt else 0
                result.append({
                    "id":       u.get("id", ""),
                    "name":     name,
                    "username": u.get("username",""),
                    "role": u.get("role") or "agent",
                    "total":    total, "done": done, "missed": missed,
                    "avg_resp": fmt_secs(avg),
                    "rate":     round(done/total*100) if total else 0,
                })
            result.sort(key=lambda x: -x["total"])
            return jsonify(result)
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_agents error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500
