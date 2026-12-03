"""developer: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
import os
import time
import urllib.parse, urllib.request
from datetime import datetime
from datetime import timezone
from pathlib import Path
from backend.core.app_time import chicago_date_str
from backend.core.app_time import chicago_now
from backend.storage import case_store
from backend.storage import db as kurtex_db
from flask import jsonify
from flask import request
from flask import session


def register_developer(*,
    app,
    logger,
    data_dir,
    today_str,
    is_testing,
    load_cases,
    serialize_case,
    _website_role,
    _users_manager_only,
    _developer_only,
    _current_viewer_role,
    _read_ai_knowledge,
    CLOUDFLARE_ACCOUNT_ID,
    CLOUDFLARE_API_TOKEN,
    KURTEX_AI_MODEL,
    KURTEX_AI_FAST_TEXT_MODEL,
    BOT_TOKEN,
):
    _DEV_SERVER_STARTED_AT = time.time()


    @app.route("/api/developer/phase2-status")
    def api_developer_phase2_status():
        actor = session.get("user") or {}
        if not actor.get("id"):
            return jsonify(error="unauthorized"), 401
        from backend.storage.user_store import get_user
        stored = get_user(int(actor["id"]))
        if not stored or stored.get("role") != "developer":
            return jsonify(error="forbidden"), 403
        from scripts.phase2_recovery_cleanup import guard
        from backend.storage.postgres_runtime import pool
        try:
            guard()
            with pool().connection() as conn, conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                clean = conn.execute("SELECT recovery,result,completed_at FROM kurtex_maintenance.phase2_cleanup_receipt WHERE version=1").fetchone()
                smoke = conn.execute("SELECT passed,failed,results,checked_at FROM kurtex_maintenance.phase2_api_smoke WHERE version=1").fetchone()
            recovery = {name: {k:v for k,v in item.items() if k in ("restored","source_backup","tables")}
                        for name,item in clean[0].items()} if clean else {}
            response = jsonify(storage="postgresql", cleanup=clean[1] if clean else None,
                recovery=recovery, cleanup_checked_at=clean[2].isoformat() if clean else None,
                api_smoke={"passed":smoke[0],"failed":smoke[1],"routes":smoke[2],"checked_at":smoke[3].isoformat()} if smoke else None,
                browser_verified=False, full_disaster_recovery_verified=False)
            response.headers["Cache-Control"]="no-store"
            return response
        except Exception:
            return jsonify(error="Phase 2 evidence unavailable"),503


    @app.route("/api/developer/worker-status")
    def api_developer_worker_status():
        if not session.get("user"):
            return jsonify(error="unauthorized"), 401
        if not _developer_only():
            return jsonify(error="forbidden"), 403
        from scripts.v2_worker import queue_snapshot
        try:
            snapshot = queue_snapshot()
        except Exception as exc:
            logger.warning("Worker status unavailable: %s", type(exc).__name__)
            response = jsonify(error="Worker status unavailable")
            response.status_code = 503
        else:
            response = jsonify(**snapshot)
            if not snapshot["active_workers"]:
                response.status_code = 503
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/api/developer/status")
    def api_developer_status():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if not _developer_only(): return jsonify({"error":"forbidden"}), 403
        import platform, shutil, sys as _sys
        t0 = time.perf_counter()
        from backend.storage.user_store import get_all_users
        from backend.core.app_time import chicago_date_str, today_str
        data_dir = Path(os.getenv("DATA_DIR", "/app/data"))
        try:
            data_writable = data_dir.exists() and os.access(str(data_dir), os.W_OK)
        except Exception:
            data_writable = False
        try:
            cases = load_cases()
        except Exception:
            cases = []
        today = today_str()
        received_today = sum(1 for c in cases if chicago_date_str(c.get("opened_at")) == today)
        resolved_today = sum(1 for c in cases if c.get("status") == "done" and chicago_date_str(c.get("closed_at")) == today)
        assigned_now = sum(1 for c in cases if c.get("status") == "assigned")
        reported_now = sum(1 for c in cases if c.get("status") == "reported")
        done_total = sum(1 for c in cases if str(c.get("status") or "").lower() in ("done", "resolved", "closed"))
        missed_total = sum(1 for c in cases if str(c.get("status") or "").lower() == "missed")
        open_total = max(0, len(cases) - done_total)

        heartbeat = {}
        heartbeat_path = data_dir / "bot_runtime.json"
        try:
            heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8")) if heartbeat_path.exists() else {}
        except Exception:
            heartbeat = {}
        heartbeat_age = None
        bot_alive = False
        try:
            hb = datetime.fromisoformat(str(heartbeat.get("heartbeat_at") or "").replace("Z", "+00:00"))
            if hb.tzinfo is None: hb = hb.replace(tzinfo=timezone.utc)
            heartbeat_age = max(0, int((datetime.now(timezone.utc) - hb).total_seconds()))
            bot_alive = heartbeat_age <= 75 and bool(heartbeat.get("polling_running"))
        except Exception:
            pass
        uptime_seconds = None
        try:
            started = datetime.fromisoformat(str(heartbeat.get("started_at") or "").replace("Z", "+00:00"))
            if started.tzinfo is None: started = started.replace(tzinfo=timezone.utc)
            uptime_seconds = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
        except Exception:
            pass

        # System & resource telemetry
        memory_rss_mb = None
        try:
            import resource as _res
            rss = _res.getrusage(_res.RUSAGE_SELF).ru_maxrss
            memory_rss_mb = round(rss / (1024 * 1024), 1) if _sys.platform == "darwin" else round(rss / 1024.0, 1)
        except Exception:
            pass
        disk_info = {"total_gb": None, "used_gb": None, "free_gb": None, "used_pct": None}
        try:
            du = shutil.disk_usage(str(data_dir if data_dir.exists() else Path(".")))
            disk_info = {
                "total_gb": round(du.total / (1024 ** 3), 2),
                "used_gb": round(du.used / (1024 ** 3), 2),
                "free_gb": round(du.free / (1024 ** 3), 2),
                "used_pct": round((du.used / du.total) * 100, 1) if du.total else 0,
            }
        except Exception:
            pass

        # Storage file breakdown inside data_dir()
        storage_files = []
        storage_total_bytes = 0
        try:
            if data_dir.exists():
                for entry in data_dir.iterdir():
                    if entry.is_file():
                        st = entry.stat()
                        storage_total_bytes += st.st_size
                        storage_files.append({
                            "name": entry.name,
                            "size_kb": round(st.st_size / 1024.0, 1),
                            "updated_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                        })
                storage_files.sort(key=lambda x: x["size_kb"], reverse=True)
        except Exception:
            pass

        # AI & DB counters
        kb_count = 0
        try:
            kb_count = len(_read_ai_knowledge())
        except Exception:
            pass
        ai_chats_count = 0
        try:
            ai_chats_count = len(kurtex_db.list_ai_chats(data_dir())) if hasattr(kurtex_db, "list_ai_chats") else 0
        except Exception:
            pass
        cases_version = None
        try:
            cases_version = kurtex_db.get_version("cases_version", data_dir())
        except Exception:
            pass
        on_duty_count = 0
        active_shift_name = ""
        try:
            from backend.storage import shift_store
            snap = shift_store.get_on_duty_snapshot() if hasattr(shift_store, "get_on_duty_snapshot") else {}
            on_duty_count = len(snap.get("on_duty_users") or [])
            active_shift_name = str(snap.get("current_shift_name") or "")
        except Exception:
            pass

        all_users = get_all_users()
        ai_ok = bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN)
        tg_ok = bool(os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN"))
        env_name = "Railway" if os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_PROJECT_ID") else "Local"
        git_sha = (os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT") or "")[:8]
        git_branch = os.getenv("RAILWAY_GIT_BRANCH") or ""
        response_ms = round((time.perf_counter() - t0) * 1000, 1)

        return jsonify({
            "telegram_configured": tg_ok,
            "ai_configured": ai_ok,
            "data_writable": data_writable,
            "data_dir": str(data_dir),
            "case_count": len(cases),
            "user_count": len(all_users),
            "ai_model": KURTEX_AI_MODEL if ai_ok else "",
            "environment": env_name,
            "response_ms": response_ms,
            "system": {
                "python_version": platform.python_version(),
                "platform": platform.system(),
                "pid": os.getpid(),
                "api_uptime_seconds": max(0, int(time.time() - _DEV_SERVER_STARTED_AT)),
                "memory_rss_mb": memory_rss_mb,
                "disk": disk_info,
                "git_commit": git_sha,
                "git_branch": git_branch,
                "railway_service": os.getenv("RAILWAY_SERVICE_NAME") or heartbeat.get("railway_service", ""),
                "railway_environment": os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT") or heartbeat.get("railway_environment", ""),
                "railway_deployment_id": (os.getenv("RAILWAY_DEPLOYMENT_ID") or heartbeat.get("railway_deployment_id", ""))[:12],
                "server_time_chicago": chicago_now().strftime("%b %d, %I:%M %p %Z"),
                "server_time_utc": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
            },
            "ai_stack": {
                "configured": ai_ok,
                "text_model": KURTEX_AI_FAST_TEXT_MODEL if ai_ok else "",
                "vision_model": KURTEX_AI_MODEL if ai_ok else "",
                "fast_case_engine": True,
                "knowledge_count": kb_count,
                "chats_count": ai_chats_count,
            },
            "storage": {
                "data_dir": str(data_dir),
                "writable": data_writable,
                "total_mb": round(storage_total_bytes / (1024 * 1024), 2),
                "file_count": len(storage_files),
                "files": storage_files[:8],
            },
            "queue_metrics": {
                "total_cases": len(cases),
                "open_cases": open_total,
                "assigned_now": assigned_now,
                "reported_now": reported_now,
                "missed_cases": missed_total,
                "done_cases": done_total,
                "cases_version": cases_version,
                "on_duty_count": on_duty_count,
                "active_shift_name": active_shift_name,
            },
            "env_checks": [
                {"key": "BOT_TOKEN", "ok": tg_ok, "detail": "Telegram bot credentials"},
                {"key": "CLOUDFLARE_AI", "ok": ai_ok, "detail": "Workers AI account + token"},
                {"key": "DATA_DIR", "ok": data_writable, "detail": str(data_dir)},
                {"key": "SESSION_SECRET", "ok": bool(os.getenv("SESSION_SECRET") or os.getenv("SECRET_KEY")), "detail": "Signed session cookie key"},
                {"key": "RAILWAY_RUNTIME", "ok": env_name == "Railway", "detail": env_name},
            ],
            "bot_runtime": {
                "alive": bot_alive,
                "heartbeat_age_seconds": heartbeat_age,
                "uptime_seconds": uptime_seconds,
                "started_at": heartbeat.get("started_at"),
                "last_update_at": heartbeat.get("last_update_at"),
                "updates_processed": heartbeat.get("updates_processed", 0),
                "callbacks_processed": heartbeat.get("callbacks_processed", 0),
                "polling_running": bool(heartbeat.get("polling_running")),
                "username": heartbeat.get("username", ""),
                "railway_service": heartbeat.get("railway_service", ""),
                "railway_environment": heartbeat.get("railway_environment", ""),
                "railway_deployment_id": heartbeat.get("railway_deployment_id", ""),
                "received_today": received_today,
                "resolved_today": resolved_today,
                "assigned_now": assigned_now,
                "reported_now": reported_now,
            },
        })

    @app.route("/api/developer/test/telegram", methods=["POST"])
    def api_developer_test_telegram():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if not _developer_only(): return jsonify({"error":"forbidden"}), 403
        token = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
        if not token: return jsonify({"ok":False,"error":"Telegram bot token is not configured"}), 503
        try:
            import urllib.request
            with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=8) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if not payload.get("ok"): raise RuntimeError("Telegram API returned an unsuccessful response")
            result = payload.get("result") or {}
            return jsonify({"ok":True,"username":result.get("username",""),"id":result.get("id")})
        except Exception as e:
            logger.warning("Developer Telegram connection test failed: %s", e)
            return jsonify({"ok":False,"error":"Telegram connection failed. Check Railway logs."}), 503

    @app.route("/api/developer/users", methods=["GET", "POST"])
    def api_developer_users():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if not _users_manager_only(): return jsonify({"error":"forbidden"}), 403
        from backend.storage.user_store import get_all_user_dicts, add_user, VALID_ROLES
        if request.method == "GET":
            from backend.storage.case_store import get_workspace_board_cases
            active_counts = {}
            try:
                for bc in get_workspace_board_cases("2026-10-12"):
                    aid = str(bc.get("agent_id") or "").strip()
                    if aid:
                        active_counts[aid] = active_counts.get(aid, 0) + 1
            except Exception:
                pass
            users = []
            for u in sorted(get_all_user_dicts(), key=lambda u: ((u.get("name") or "").lower(), str(u.get("id")))):
                users.append({**u, "active_cases": active_counts.get(str(u.get("id") or ""), 0)})
            return jsonify({"users": users, "can_manage_developers": _developer_only()})
        payload = request.get_json(silent=True) or {}
        try: user_id = int(str(payload.get("id", "")).strip())
        except Exception: return jsonify({"error":"Enter a valid Telegram user ID."}), 400
        name = str(payload.get("name") or "").strip()
        username = str(payload.get("username") or "").strip().lstrip("@")
        role = str(payload.get("role") or "agent").strip()
        if not name: return jsonify({"error":"Name is required."}), 400
        if role not in VALID_ROLES: return jsonify({"error":"Invalid role."}), 400
        if role == "developer" and not _developer_only():
            return jsonify({"error":"Only developers can create or assign developer access."}), 403
        if not add_user(user_id, name, username, role): return jsonify({"error":"Unable to save user."}), 400
        return jsonify({"ok":True})

    @app.route("/api/developer/users/<int:user_id>", methods=["PATCH", "DELETE"])
    def api_developer_user(user_id):
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if not _users_manager_only(): return jsonify({"error":"forbidden"}), 403
        from backend.storage.user_store import get_user, edit_user, remove_user, VALID_ROLES
        from backend.storage.case_store import sync_user_display_on_cases
        is_dev = _developer_only()
        current_id = int(session["user"].get("id") or 0)
        target_user = get_user(user_id)
        if target_user and target_user.get("role") == "developer" and not is_dev:
            return jsonify({"error":"Only developers can modify or remove developer accounts."}), 403
        if request.method == "DELETE":
            if user_id == current_id: return jsonify({"error":"You cannot remove your own access while signed in."}), 400
            if not remove_user(user_id): return jsonify({"error":"User not found."}), 404
            return jsonify({"ok":True})
        payload = request.get_json(silent=True) or {}
        role = str(payload.get("role") or (target_user or {}).get("role") or "agent").strip()
        name = str(payload.get("name") or (target_user or {}).get("name") or "").strip()
        username = str(payload.get("username") if "username" in payload else (target_user or {}).get("username") or "").strip().lstrip("@")
        if role not in VALID_ROLES: return jsonify({"error":"Invalid role."}), 400
        if role == "developer" and not is_dev:
            return jsonify({"error":"Only developers can assign the Developer role."}), 403
        if not name: return jsonify({"error":"Name is required."}), 400
        if user_id == current_id and _website_role(role) != _website_role(session["user"].get("role") or "agent"):
            return jsonify({"error":"You cannot change your own admin role while signed in."}), 400
        new_id = None
        if payload.get("new_id") not in (None, ""):
            try:
                new_id = int(str(payload.get("new_id")).strip())
            except Exception:
                return jsonify({"error":"Enter a valid Telegram user ID."}), 400
            if new_id != user_id and user_id == current_id:
                return jsonify({"error":"You cannot change your own active Telegram ID while signed in."}), 400
        extra = {k: payload[k] for k in ("title", "phone", "email", "notes") if k in payload} or None
        try:
            ok = edit_user(user_id, name, username, role, new_user_id=new_id, extra=extra)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if not ok:
            return jsonify({"error":"User not found."}), 404
        effective_id = new_id if new_id is not None else user_id
        synced_cases = 0
        if payload.get("sync_case_names", True):
            synced_cases = sync_user_display_on_cases(effective_id, name, username)
        return jsonify({"ok":True, "id": effective_id, "synced_cases": synced_cases})


    @app.route("/api/developer/users/<int:user_id>/cases", methods=["GET", "POST"])
    def api_developer_user_cases(user_id):
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        if not _users_manager_only(): return jsonify({"error":"forbidden"}), 403
        from backend.storage.user_store import get_user, get_all_user_dicts
        from backend.storage.case_store import bulk_update_user_cases, is_maintenance_report
        is_dev = _developer_only()
        target_user = get_user(user_id)
        if request.method == "GET":
            all_cases = load_cases()
            active_cases = []
            done_cases = []
            for c in all_cases:
                if not is_maintenance_report(c) or c.get("board_hidden"):
                    continue
                if str(c.get("agent_id") or "") != str(user_id):
                    continue
                if not is_dev and is_testing(c):
                    continue
                row = serialize_case(c)
                if c.get("status") == "reported" and not c.get("closed_at") and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12":
                    active_cases.append(row)
                elif c.get("status") == "done" and any(isinstance(h, dict) and h.get("action") == "close" for h in (c.get("workspace_history") or [])):
                    done_cases.append(row)
            active_cases.sort(key=lambda r: r.get("reported_at") or r.get("opened_raw") or "", reverse=True)
            done_cases.sort(key=lambda r: r.get("closed") or "", reverse=True)
            roster = sorted(get_all_user_dicts(), key=lambda u: ((u.get("name") or "").lower(), str(u.get("id"))))
            return jsonify({
                "ok": True,
                "user": ({**target_user, "id": user_id} if target_user else {"id": user_id, "name": f"Agent {user_id}"}),
                "active_cases": active_cases,
                "done_cases": done_cases[:40],
                "roster": roster,
            })
        payload = request.get_json(silent=True) or {}
        actor = {**session["user"], "role": _current_viewer_role(session["user"])}
        try:
            res = bulk_update_user_cases(actor, user_id, payload)
            return jsonify({"ok": True, **res})
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    # в”Ђв”Ђ API в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ

    return (
        _DEV_SERVER_STARTED_AT,
        api_developer_phase2_status,
        api_developer_status,
        api_developer_test_telegram,
        api_developer_users,
        api_developer_user,
        api_developer_user_cases,
    )
