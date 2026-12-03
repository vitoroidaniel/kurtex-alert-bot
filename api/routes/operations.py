"""Shift management and operational health endpoints.

The composition root supplies role normalization, permissions and the configured
data directory. This module does not import api.server, launch Telegram, create
database connections at import time or change existing HTTP contracts.
"""
import hmac
import json
from flask import g, jsonify, request, session

from backend.core.app_time import chicago_now
from backend.storage import db as kurtex_db


def register_operations_routes(app, *, website_role, load_role_permissions, data_dir):
    """Register the existing operational endpoints on the supplied Flask app."""
    _website_role = website_role
    _load_role_permissions = load_role_permissions
    DATA_DIR = data_dir

    _SHIFT_TIMEZONES = [
        "America/Chicago",
        "America/New_York",
        "America/Denver",
        "America/Los_Angeles",
        "Europe/Chisinau",
        "UTC",
    ]


    def _shifts_actor(*, write: bool = False):
        from backend.storage.user_store import get_user
        user = session.get("user")
        if not user:
            return None, (jsonify({"error": "Sign in required."}), 401)
        if write:
            token = session.get("workspace_csrf", "")
            if not getattr(g, "mobile_authenticated", False) and (
                not token or not hmac.compare_digest(token, request.headers.get("X-Workspace-CSRF", ""))
            ):
                return None, (jsonify({"error": "Reload the page before updating shifts."}), 403)
        stored = get_user(user["id"])
        if not stored:
            return None, (jsonify({"error": "Access denied."}), 403)
        role = _website_role(stored.get("role"))
        perms = _load_role_permissions().get(role, [])
        if write:
            if role not in ("developer", "super_admin"):
                return None, (jsonify({"error": "Only managers or developers can configure shifts."}), 403)
        elif role not in ("developer", "super_admin") and not any(p in perms for p in ("shifts", "agents", "cases")):
            return None, (jsonify({"error": "Access denied."}), 403)
        return {**stored, "id": int(user["id"]), "role": role}, None


    def _shifts_payload(actor):
        from backend.storage import shift_store, user_store
        from backend.core import shift_manager
        state = shift_store.get_on_shift_state()
        on_duty_set = set(state["on_duty_user_ids"])
        user_shift_map: dict[int, list[str]] = {}
        for s in state["shifts"]:
            for uid in s.get("user_ids") or []:
                user_shift_map.setdefault(uid, []).append(s["id"])
        users_out = []
        for u in sorted(
            user_store.get_all_user_dicts(),
            key=lambda x: ((x.get("name") or "").casefold(), x["id"]),
        ):
            if u.get("role") not in ("agent", "super_admin"):
                continue
            users_out.append({
                "id": u["id"],
                "name": u["name"],
                "username": u.get("username", ""),
                "role": u["role"],
                "shift_ids": user_shift_map.get(u["id"], []),
                "on_duty": u["id"] in on_duty_set,
            })
        return {
            "shifts": state["shifts"],
            "users": users_out,
            "active_shift_ids": [s["id"] for s in state["active_shifts"]],
            "on_duty_user_ids": state["on_duty_user_ids"],
            "current_shift_name": shift_manager.get_current_shift_name(),
            "using_fallback": state["using_fallback"],
            "has_configured_shifts": state["has_configured_shifts"],
            "can_manage": actor["role"] in ("developer", "super_admin"),
            "server_time_chicago": chicago_now().strftime("%Y-%m-%d %H:%M %Z"),
            "timezones": _SHIFT_TIMEZONES,
        }


    @app.route("/api/shifts", methods=["GET", "POST"])
    def api_shifts():
        is_write = request.method == "POST"
        actor, error = _shifts_actor(write=is_write)
        if error:
            return error
        if not is_write:
            return jsonify(_shifts_payload(actor))

        from backend.storage import shift_store
        data = request.get_json(silent=True) or {}
        try:
            created = shift_store.create_shift(
                name=data.get("name", ""),
                start_time=data.get("start_time", ""),
                end_time=data.get("end_time", ""),
                days=data.get("days", []),
                timezone=data.get("timezone", "America/Chicago"),
                enabled=bool(data.get("enabled", True)),
                user_ids=data.get("user_ids"),
            )
            return jsonify({"ok": True, "shift": created, **_shifts_payload(actor)}), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400


    @app.route("/api/shifts/<shift_id>", methods=["PATCH", "DELETE"])
    def api_shift_item(shift_id):
        actor, error = _shifts_actor(write=True)
        if error:
            return error
        from backend.storage import shift_store
        if request.method == "DELETE":
            if not shift_store.delete_shift(shift_id):
                return jsonify({"error": "Shift not found."}), 404
            return jsonify({"ok": True, **_shifts_payload(actor)})
        data = request.get_json(silent=True) or {}
        try:
            updated = shift_store.update_shift(
                shift_id,
                name=data["name"] if "name" in data else None,
                start_time=data["start_time"] if "start_time" in data else None,
                end_time=data["end_time"] if "end_time" in data else None,
                days=data["days"] if "days" in data else None,
                timezone=data["timezone"] if "timezone" in data else None,
                enabled=data["enabled"] if "enabled" in data else None,
                user_ids=data["user_ids"] if "user_ids" in data else None,
            )
            return jsonify({"ok": True, "shift": updated, **_shifts_payload(actor)})
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400


    @app.route("/api/shifts/users/<int:user_id>", methods=["PUT"])
    def api_shift_user_assignments(user_id):
        actor, error = _shifts_actor(write=True)
        if error:
            return error
        from backend.storage import shift_store
        data = request.get_json(silent=True) or {}
        shift_ids = data.get("shift_ids")
        if not isinstance(shift_ids, list):
            return jsonify({"error": "shift_ids must be a list."}), 400
        try:
            assigned = shift_store.set_user_shifts(user_id, shift_ids)
            return jsonify({"ok": True, "user_id": user_id, "shift_ids": assigned, **_shifts_payload(actor)})
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400


    @app.route("/api/shifts/on-duty")
    def api_shifts_on_duty():
        actor, error = _shifts_actor(write=False)
        if error:
            return error
        from backend.storage import shift_store
        from backend.core import shift_manager
        state = shift_store.get_on_shift_state()
        return jsonify({
            "current_shift_name": shift_manager.get_current_shift_name(),
            "active_shifts": state["active_shifts"],
            "on_duty_users": state["on_duty_users"],
            "using_fallback": state["using_fallback"],
            "server_time_chicago": chicago_now().strftime("%Y-%m-%d %H:%M %Z"),
        })


    @app.route("/api/bot/health")
    def api_bot_health():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        from backend.storage import shift_store
        db_file = DATA_DIR / "kurtex.sqlite3"
        db_bytes = 0 if kurtex_db.postgres_enabled() else (db_file.stat().st_size if db_file.exists() else 0)
        with kurtex_db.read_conn(DATA_DIR) as conn:
            if kurtex_db.postgres_enabled():
                db_bytes = int(conn.execute("SELECT pg_database_size(current_database())").fetchone()[0])
            status_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM cases GROUP BY status").fetchall()
            alerts_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM active_alerts").fetchone()["cnt"]
            users_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        counts = {r["status"]: int(r["cnt"]) for r in status_rows}
        hb_path = DATA_DIR / "bot_runtime.json"
        heartbeat = {}
        try:
            if hb_path.exists():
                heartbeat = json.loads(hb_path.read_text(encoding="utf-8"))
        except Exception:
            heartbeat = {}
        shift_state = shift_store.get_on_shift_state()
        return jsonify({
            "ok": True,
            "storage": "postgresql" if kurtex_db.postgres_enabled() else "sqlite-wal",
            "db_bytes": db_bytes,
            "cases_version": kurtex_db.get_version("cases_version", DATA_DIR),
            "case_counts": counts,
            "active_alerts": int(alerts_cnt),
            "users_count": int(users_cnt),
            "on_duty_count": len(shift_state["on_duty_user_ids"]),
            "bot_runtime": heartbeat,
        })

    # Preserve named handler references for existing imports and diagnostics.
    return api_shifts, api_shift_item, api_shift_user_assignments, api_shifts_on_duty, api_bot_health
