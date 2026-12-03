"""analytics: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import re
import time
from collections import Counter
from collections import defaultdict
from datetime import timedelta
from threading import Lock
from backend.core.app_time import chicago_now
from backend.core.app_time import chicago_timestamp
from backend.core.case_snapshot import DataUnavailable
from backend.storage import db as kurtex_db
from flask import g
from flask import jsonify
from flask import session


def register_analytics(*,
    app,
    logger,
    data_dir,
    use_default_cases,
    top_units_for,
    today_str,
    week_start_str,
    month_start_str,
    norm_uname,
    case_local_date,
    fmt_secs,
    is_testing,
    load_cases,
):
    _stats_cache_lock = Lock()
    _stats_cache = {"entry": None}


    @app.route("/api/stats")
    def api_stats():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        try:
            cache_key = None
            if use_default_cases() and (kurtex_db.postgres_enabled() or (data_dir() / "kurtex.sqlite3").exists()):
                try:
                    ver = kurtex_db.get_version("cases_version", data_dir())
                    cache_key = (str(data_dir().resolve()), ver, today_str())
                    with _stats_cache_lock:
                        cached = _stats_cache.get("entry")
                        if cached and cached[0] == cache_key:
                            g.case_data_stale = cached[1]
                            return jsonify(cached[2])
                except Exception:
                    cache_key = None

            cases = load_cases()
            today = today_str(); wk = week_start_str(); mo = month_start_str()
            real = [c for c in cases if not is_testing(c)]
            tc = [c for c in real if case_local_date(c) == today]
            wc = [c for c in real if case_local_date(c) >= wk]
            mc = [c for c in real if case_local_date(c) >= mo]
            st = Counter(c.get("status","open") for c in tc)

            def lb(lst):
                cnt = Counter(c["agent_name"] for c in lst if c.get("agent_name") and c.get("status") in ("assigned","reported","done"))
                return [{"name":n,"count":v} for n,v in cnt.most_common(10)]

            user_id_by_name = {}
            try:
                from backend.storage.user_store import get_all_user_dicts
                for u in get_all_user_dicts():
                    uid = str(u.get("id") or "").strip()
                    if not uid:
                        continue
                    for key in (u.get("name"), u.get("first_name"), u.get("username")):
                        k = str(key or "").strip().lstrip("@").casefold()
                        if k and k not in user_id_by_name:
                            user_id_by_name[k] = uid
            except Exception:
                pass

            def agent_performance(lst):
                agents = {}
                for c in lst:
                    name = (c.get("agent_name") or "").strip()
                    if not name:
                        continue
                    aid = str(c.get("agent_id") or "").strip()
                    if not aid:
                        aid = user_id_by_name.get(name.casefold()) or user_id_by_name.get(norm_uname(c.get("agent_username")).casefold(), "")
                    a = agents.setdefault(name, {"id": aid, "name": name, "handled": 0, "resolved": 0, "active": 0, "missed": 0, "reassigned": 0})
                    if aid and not a.get("id"):
                        a["id"] = aid
                    a["handled"] += 1
                    status = c.get("status") or "open"
                    if status == "done": a["resolved"] += 1
                    elif status in ("assigned", "reported", "open"): a["active"] += 1
                    if status == "missed": a["missed"] += 1
                    if c.get("reassigned"): a["reassigned"] += 1
                return sorted(agents.values(), key=lambda a: (-a["resolved"], -a["handled"], a["missed"], a["name"].lower()))

            def performance_summary(lst):
                perf = agent_performance(lst)
                return {
                    "total": len(lst),
                    "resolved": sum(1 for c in lst if c.get("status") == "done"),
                    "active": sum(1 for c in lst if c.get("status") in ("open", "assigned", "reported")),
                    "missed": sum(1 for c in lst if c.get("status") == "missed"),
                    "reassigned": sum(1 for c in lst if c.get("reassigned")),
                    "agents": perf,
                }

            def performance_trend(days):
                # Today needs more than a single point, otherwise a line chart renders as dots.
                # Use 2-hour Chicago-time buckets for Today; longer ranges remain daily.
                if days == 1:
                    now = chicago_now()
                    today_date = now.date()
                    buckets = []
                    for hour in range(0, 24, 2):
                        bucket_start = hour
                        bucket_end = hour + 2
                        opened_count = 0
                        resolved_count = 0
                        for c in real:
                            opened = chicago_timestamp(c.get("opened_at")) if c.get("opened_at") else None
                            if opened and opened.date() == today_date and bucket_start <= opened.hour < bucket_end:
                                opened_count += 1
                            closed = chicago_timestamp(c.get("closed_at")) if c.get("closed_at") else None
                            if closed and closed.date() == today_date and bucket_start <= closed.hour < bucket_end:
                                resolved_count += 1
                        label_hour = hour % 12 or 12
                        suffix = "AM" if hour < 12 else "PM"
                        buckets.append({"date": f"{label_hour} {suffix}", "total": opened_count, "resolved": resolved_count})
                    return buckets
                end = chicago_now().date()
                start = end - timedelta(days=days - 1)
                buckets = []
                for i in range(days):
                    d = start + timedelta(days=i)
                    ds = d.isoformat()
                    day_cases = [c for c in real if case_local_date(c) == ds]
                    buckets.append({
                        "date": d.strftime("%b %d"),
                        "total": len(day_cases),
                        "resolved": sum(1 for c in day_cases if c.get("status") == "done"),
                        "missed": sum(1 for c in day_cases if c.get("status") == "missed"),
                    })
                return buckets
            # Group resolution rates (all-time, min 3 cases to be meaningful)
            from collections import defaultdict
            grp_data = defaultdict(lambda: {"total":0,"done":0,"missed":0})
            for c in real:
                gn = c.get("group_name","Unknown") or "Unknown"
                grp_data[gn]["total"] += 1
                if c.get("status") == "done":   grp_data[gn]["done"] += 1
                if c.get("status") == "missed": grp_data[gn]["missed"] += 1
            group_stats = []
            for gn, d in grp_data.items():
                if d["total"] >= 1:
                    rate = round(d["done"]/d["total"]*100) if d["total"] else 0
                    group_stats.append({"name":gn,"total":d["total"],"done":d["done"],"missed":d["missed"],"rate":rate})
            group_stats.sort(key=lambda x: -x["total"])

            # Home cards use actual case records; one unit is counted once across its reports.
            # Counts describe units with recorded cases, not an external asset inventory.
            period_cases = {
                "day": [c for c in real if case_local_date(c) == today],
                "week": [c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=6)).isoformat()],
                "month": [c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=29)).isoformat()],
            }
            def fleet_card_period(lst):
                units = {(str(c.get("unit_number") or "").strip().casefold(),
                          str(c.get("vehicle_type") or "").strip().casefold())
                         for c in lst if str(c.get("unit_number") or "").strip()}
                active_agents = {str(c.get("agent_name") or "").strip().casefold()
                                 for c in lst if str(c.get("agent_name") or "").strip()
                                 and str(c.get("status") or "").lower() in ("open", "assigned", "reported")}
                statuses = Counter(str(c.get("status") or "open").lower() for c in lst)
                return {"unit_count": len(units), "active_agent_count": len(active_agents),
                        "status_counts": {"resolved": statuses.get("done", 0)+statuses.get("resolved",0)+statuses.get("closed",0),
                                          "active": sum(statuses.get(x,0) for x in ("open", "assigned", "reported")),
                                          "missed": statuses.get("missed",0),
                                          "other": sum(v for k,v in statuses.items() if k not in ("done","resolved","closed","open","assigned","reported","missed"))}}
            home_periods = {key: fleet_card_period(value) for key,value in period_cases.items()}
            top_problem_units = top_units_for(real, 6)
            hashtags = re.findall(r'#\w+', " ".join(c.get("description","") for c in real).lower())
            rt = [c["response_secs"] for c in real if c.get("response_secs") is not None]
            avg = int(sum(rt)/len(rt)) if rt else 0
            payload = {
                "today": {"total":len(tc),"open":st.get("open",0),"assigned":st.get("assigned",0)+st.get("reported",0),"done":st.get("done",0),"missed":st.get("missed",0)},
                "week":  {"total":len(wc),"done":sum(1 for c in wc if c.get("status")=="done"),"missed":sum(1 for c in wc if c.get("status")=="missed")},
                "month": {"total":len(mc),"done":sum(1 for c in mc if c.get("status")=="done"),"missed":sum(1 for c in mc if c.get("status")=="missed")},
                "all_time": {"total":len(cases),"done":sum(1 for c in cases if c.get("status")=="done"),"avg_resp":fmt_secs(avg)},
                "leaderboard_day": lb(tc), "leaderboard_week": lb(wc), "leaderboard_month": lb(mc), "leaderboard_all": lb(real),
                "performance_day": performance_summary(tc),
                "performance_week": performance_summary([c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=6)).isoformat()]),
                "performance_month": performance_summary([c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=29)).isoformat()]),
                "performance_trend_day": performance_trend(1),
                "performance_trend_week": performance_trend(7),
                "performance_trend_month": performance_trend(30),
                "top_groups": group_stats[:6],
                "top_problem_units": top_problem_units,
                "top_problem_units_day": top_units_for(tc, 6),
                "top_problem_units_week": top_units_for(wc, 6),
                "top_problem_units_month": top_units_for(mc, 6),
                "top_problem_units_all": top_problem_units,
                "top_words": [{"word":w,"count":v} for w,v in Counter(hashtags).most_common(15)],
                "home_periods": home_periods,
                "reassigned_count": sum(1 for c in cases if c.get("reassigned")),
            }
            if not getattr(g, "case_data_stale", False) and use_default_cases() and (kurtex_db.postgres_enabled() or (data_dir() / "kurtex.sqlite3").exists()):
                try:
                    ver_after = kurtex_db.get_version("cases_version", data_dir())
                    # Do not label a pre-write snapshot with a newer committed version.
                    if cache_key == (str(data_dir().resolve()), ver_after, today):
                        with _stats_cache_lock:
                            _stats_cache["entry"] = (cache_key, False, payload)
                except Exception:
                    pass
            return jsonify(payload)
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_stats error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500

    return (
        _stats_cache_lock,
        _stats_cache,
        api_stats,
    )
