"""agents: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
import time
from pathlib import Path
from flask import current_app
import urllib.parse, urllib.request
from backend.core.case_snapshot import DataUnavailable
from backend.storage import db as kurtex_db
from flask import jsonify
from flask import request
from flask import session
from flask import Response
from flask import send_file


def register_agents(*,
    app,
    logger,
    data_dir,
    _duplicate_user_names,
    matches_agent,
    today_str,
    week_start_str,
    month_start_str,
    norm_uname,
    case_local_date,
    fmt_secs,
    load_cases,
    serialize_case,
    _website_role,
    _current_allowed_pages,
    BOT_TOKEN,
):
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
            dup_names = _duplicate_user_names()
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
        if "agents" not in _current_allowed_pages():
            return jsonify({"error":"forbidden"}), 403
        try:
            cases = load_cases()
            users = []
            all_users = []
            try:
                from backend.storage.user_store import get_all_user_dicts
                all_users = get_all_user_dicts()
                users = [u for u in all_users if (u.get("role") or "") in ("agent","super_admin","developer")]
            except Exception as e:
                logger.error(f"user_store error: {e}")
            dup_names = _duplicate_user_names(all_users)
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


    _AVATAR_CACHE = {}  # tg_user_id -> (expires_at, bytes_or_None, mime)
    _AVATAR_TTL_OK = 6 * 3600
    _AVATAR_TTL_MISS = 1800


    @app.route("/api/avatar/<int:tg_user_id>")
    def api_telegram_avatar(tg_user_id):
        if not session.get("user"):
            return ("", 401)
        if not BOT_TOKEN or tg_user_id <= 0:
            return ("", 404)
        now = time.time()
        cached = _AVATAR_CACHE.get(tg_user_id)
        if cached and cached[0] > now:
            if cached[1]:
                return Response(
                    cached[1],
                    mimetype=cached[2],
                    headers={"Cache-Control": "private, max-age=21600"},
                )
            return ("", 404)
        try:
            photos_url = (
                "https://api.telegram.org/bot" + BOT_TOKEN + "/getUserProfilePhotos?"
                + urllib.parse.urlencode({"user_id": tg_user_id, "limit": 1})
            )
            with urllib.request.urlopen(photos_url, timeout=4) as r:
                pdata = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
            photos = (pdata.get("result") or {}).get("photos") or []
            if not photos or not photos[0]:
                _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
                return ("", 404)
            sizes = photos[0]
            # Prefer medium small avatar (~160px) if available, otherwise smallest
            pick = sizes[0] if len(sizes) == 1 else sizes[min(1, len(sizes) - 1)]
            file_id = pick.get("file_id") or ""
            if not file_id:
                _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
                return ("", 404)
            file_url = (
                "https://api.telegram.org/bot" + BOT_TOKEN + "/getFile?"
                + urllib.parse.urlencode({"file_id": file_id})
            )
            with urllib.request.urlopen(file_url, timeout=4) as r:
                fdata = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
            fpath = str((fdata.get("result") or {}).get("file_path") or "").lstrip("/")
            if not fpath or ".." in fpath:
                _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
                return ("", 404)
            safe_path = urllib.parse.quote(fpath, safe="/")
            dl_url = "https://api.telegram.org/file/bot" + BOT_TOKEN + "/" + safe_path
            with urllib.request.urlopen(dl_url, timeout=5) as r:
                raw = r.read(512 * 1024)
                mime = r.headers.get_content_type() or "image/jpeg"
                if not mime.startswith("image/"):
                    mime = "image/jpeg"
            if not raw:
                _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
                return ("", 404)
            if len(_AVATAR_CACHE) > 200:
                _AVATAR_CACHE.clear()
            _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_OK, raw, mime)
            return Response(
                raw,
                mimetype=mime,
                headers={"Cache-Control": "private, max-age=21600"},
            )
        except Exception:
            _AVATAR_CACHE[tg_user_id] = (now + _AVATAR_TTL_MISS, None, "")
            return ("", 404)


    @app.route("/favicon.ico")
    def api_favicon():
        logo = Path(current_app.static_folder) / "images" / "kurtex-logo.png"
        if logo.exists():
            return send_file(logo, mimetype="image/png", max_age=86400)
        return ("", 204)


    @app.route("/api/my_profile")
    def api_my_profile():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        try:
            user  = session["user"]
            name  = user.get("first_name","")
            uname = norm_uname(user.get("username",""))
            cases = load_cases()
            dup_names = _duplicate_user_names()
            my_cases = [c for c in cases if matches_agent(c, user, duplicate_names=dup_names)]
            today = today_str(); wk = week_start_str()
            tc = [c for c in my_cases if case_local_date(c) == today]
            wc = [c for c in my_cases if case_local_date(c) >= wk]
            total  = len(my_cases)
            done   = sum(1 for c in my_cases if c.get("status") == "done")
            missed = sum(1 for c in my_cases if c.get("status") == "missed")
            rt     = [c["response_secs"] for c in my_cases if c.get("response_secs") is not None]
            avg    = int(sum(rt)/len(rt)) if rt else 0
            recent = sorted(my_cases, key=lambda c: c.get("opened_at",""), reverse=True)[:10]
            return jsonify({
                "id": user.get("id", ""),
                "name": name, "username": uname, "role": user.get("role","agent"),
                "total": total, "done": done, "missed": missed,
                "avg_resp": fmt_secs(avg), "rate": round(done/total*100) if total else 0,
                "today_total": len(tc), "today_done": sum(1 for c in tc if c.get("status")=="done"),
                "week_total":  len(wc), "week_done":  sum(1 for c in wc if c.get("status")=="done"),
                "recent": [serialize_case(c) for c in recent],
            })
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_my_profile error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500



    @app.route("/api/agents/<int:agent_id>/cases")
    def api_agent_cases_fast(agent_id):
        user = session.get("user")
        if not user:
            return jsonify({"error": "unauthorized"}), 401
        role = _website_role(user.get("role"))
        if role not in ("developer", "super_admin") and str(user.get("id")) != str(agent_id):
            return jsonify({"error": "forbidden"}), 403
        status_arg = (request.args.get("status") or "active").strip().lower()
        try:
            limit = max(1, min(int(request.args.get("limit", 100)), 500))
        except (TypeError, ValueError):
            limit = 100
        with kurtex_db.read_conn(data_dir()) as conn:
            if status_arg == "active":
                rows = conn.execute(
                    "SELECT data_json FROM cases WHERE agent_id=? AND status IN ('assigned','reported') ORDER BY opened_at DESC LIMIT ?",
                    (agent_id, limit),
                ).fetchall()
            elif status_arg in ("assigned", "reported", "done"):
                rows = conn.execute(
                    "SELECT data_json FROM cases WHERE agent_id=? AND status=? ORDER BY opened_at DESC LIMIT ?",
                    (agent_id, status_arg, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT data_json FROM cases WHERE agent_id=? ORDER BY opened_at DESC LIMIT ?",
                    (agent_id, limit),
                ).fetchall()
        items = [serialize_case(json.loads(r["data_json"])) for r in rows]
        return jsonify({"agent_id": agent_id, "status": status_arg, "total": len(items), "cases": items})

    return (
        api_agent,
        api_agents,
        _AVATAR_CACHE,
        _AVATAR_TTL_OK,
        _AVATAR_TTL_MISS,
        api_telegram_avatar,
        api_favicon,
        api_my_profile,
        api_agent_cases_fast,
    )
