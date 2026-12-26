"""Bot health and bounded agent-case read endpoints."""
import json
from flask import jsonify, request, session
from backend.storage import db as kurtex_db

def register(app, get_data_dir, _website_role, serialize_case):
    @app.route("/api/bot/health")
    def api_bot_health():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        from backend.storage import shift_store
        db_file = get_data_dir() / "kurtex.sqlite3"
        db_bytes = db_file.stat().st_size if db_file.exists() else 0
        with kurtex_db.read_conn(get_data_dir()) as conn:
            status_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM cases GROUP BY status").fetchall()
            alerts_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM active_alerts").fetchone()["cnt"]
            users_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        counts = {r["status"]: int(r["cnt"]) for r in status_rows}
        hb_path = get_data_dir() / "bot_runtime.json"
        heartbeat = {}
        try:
            if hb_path.exists():
                heartbeat = json.loads(hb_path.read_text(encoding="utf-8"))
        except Exception:
            heartbeat = {}
        shift_state = shift_store.get_on_shift_state()
        return jsonify({
            "ok": True,
            "storage": "sqlite-wal",
            "db_bytes": db_bytes,
            "cases_version": kurtex_db.get_version("cases_version", get_data_dir()),
            "case_counts": counts,
            "active_alerts": int(alerts_cnt),
            "users_count": int(users_cnt),
            "on_duty_count": len(shift_state["on_duty_user_ids"]),
            "bot_runtime": heartbeat,
        })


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
        with kurtex_db.read_conn(get_data_dir()) as conn:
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

    return (api_bot_health, api_agent_cases_fast,)
