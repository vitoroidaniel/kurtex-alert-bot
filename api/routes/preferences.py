"""preferences: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
from flask import jsonify
from flask import request
from flask import session


def register_preferences(*,
    app,
):
    @app.route("/api/preferences/overview", methods=["GET", "PUT"])
    def api_overview_preferences():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        from backend.storage.preference_store import get_overview, save_overview
        user_id = session["user"].get("id")
        if request.method == "GET":
            return jsonify({"overview": get_overview(user_id)})
        payload = request.get_json(silent=True) or {}
        overview = payload.get("overview")
        if not isinstance(overview, dict):
            return jsonify({"error": "Invalid overview preferences."}), 400
        allowed_widgets = {"metrics", "agents", "units", "ai_summary", "attention", "activity", "cases"}
        clean = {}
        for device in ("desktop", "mobile"):
            src = overview.get(device, {})
            if not isinstance(src, dict):
                src = {}
            order = [x for x in src.get("order", []) if x in allowed_widgets]
            order += [x for x in ("metrics", "ai_summary", "attention", "activity", "agents", "units", "cases") if x not in order]
            hidden = [x for x in src.get("hidden", []) if x in allowed_widgets]
            metrics = [x for x in src.get("metrics", []) if isinstance(x, int) and 0 <= x <= 20]
            clean[device] = {"order": order, "hidden": hidden, "metrics": metrics}
        save_overview(user_id, clean)
        return jsonify({"ok": True, "overview": clean})


    # All appearance and notification settings belong to the account, not to a tab.
    # Only known fields are accepted; no session credentials or arbitrary JSON are stored.
    _INTERFACE_BOOL_FIELDS = (
        "reduceMotion", "fixedSidebar", "compactSidebar", "rememberPage",
        "notifyNew", "notifyReported", "notifyAssigned", "notifyReassigned",
        "notifyMissed", "notifyResolved", "notifyPriority", "notifyIntelligence", "notifySound",
    )
    _INTERFACE_PAGES = {"overview", "cases", "case_workspace", "missed", "leaderboard",
                        "trends", "comparison", "fleet", "fleet_intel", "kurtex_intelligence",
                        "parts_manual", "ai_assistant", "ai_knowledge", "my_profile", "agents",
                        "users", "developer"}


    @app.route("/api/preferences/interface", methods=["GET", "PUT"])
    def api_interface_preferences():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        from backend.storage.preference_store import get_interface, save_interface
        user_id = session["user"].get("id")
        if request.method == "GET":
            return jsonify({"interface": get_interface(user_id)})
        if request.content_length is not None and request.content_length > 8192:
            return jsonify({"error": "Settings payload too large."}), 413
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("interface"), dict):
            return jsonify({"error": "Invalid interface settings."}), 400
        values = payload["interface"]
        if len(json.dumps(values)) > 4096:
            return jsonify({"error": "Settings payload too large."}), 413
        clean = {}
        for field in _INTERFACE_BOOL_FIELDS:
            if field in values:
                if not isinstance(values[field], bool):
                    return jsonify({"error": "Invalid setting: " + field}), 400
                clean[field] = values[field]
        for field, allowed in (("theme", {"light", "dark"}),
                               ("density", {"comfortable", "compact"}),
                               ("landingPage", {"overview", "cases", "parts_manual", "ai_assistant"}),
                               ("lastPage", _INTERFACE_PAGES)):
            if field in values:
                if not isinstance(values[field], str) or values[field] not in allowed:
                    return jsonify({"error": "Invalid setting: " + field}), 400
                clean[field] = values[field]
        # The store merges under one cross-process lock, avoiding lost writes.
        merged = save_interface(user_id, clean)
        return jsonify({"ok": True, "interface": merged})


    @app.route("/api/preferences/home-grid", methods=["GET", "PUT"])
    def api_home_grid_preferences():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        from backend.storage.preference_store import get_home_grid, save_home_grid
        user_id = session["user"].get("id")
        if request.method == "GET":
            return jsonify({"layout": get_home_grid(user_id)})
        payload = request.get_json(silent=True) or {}
        layout = payload.get("layout", {})
        if not isinstance(layout, dict):
            return jsonify({"error": "Invalid layout"}), 400
        allowed = {"metrics", "trend", "status", "top_agents", "recent", "activity", "attention", "briefing", "units", "my_cases", "recommendations", "reminders", "assistant", "quick_access", "banner", "metric_0", "metric_1", "metric_2", "metric_3", "metric_4", "metric_5"}
        clean = {}
        for device in ("desktop", "mobile"):
            item = layout.get(device, {})
            if not isinstance(item, dict): item = {}
            order = list(dict.fromkeys(x for x in item.get("order", []) if isinstance(x, str) and x in allowed))[:32]
            hidden = list(dict.fromkeys(x for x in item.get("hidden", []) if isinstance(x, str) and x in allowed))[:32]
            sizes = {k: int(v) for k, v in item.get("sizes", {}).items() if k in allowed and isinstance(v, int) and 1 <= v <= 6} if isinstance(item.get("sizes"), dict) else {}
            hidden_metrics = [int(x) for x in item.get("hiddenMetrics", []) if isinstance(x, int) and 0 <= x < 12][:12]
            clean[device] = {"order": order, "hidden": hidden, "sizes": sizes, "hiddenMetrics": hidden_metrics, "density": "compact" if item.get("density") == "compact" else "comfortable"}
        save_home_grid(user_id, clean)
        return jsonify({"ok": True, "layout": clean})


    # в”Ђв”Ђ Website role permissions в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ

    return (
        api_overview_preferences,
        _INTERFACE_BOOL_FIELDS,
        _INTERFACE_PAGES,
        api_interface_preferences,
        api_home_grid_preferences,
    )
