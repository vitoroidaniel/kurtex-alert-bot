"""One request for the whole Home page."""
import threading
import time
from functools import lru_cache

from flask import jsonify, request, session

from backend.core import home_overview


def register(app, server):
    building = threading.Lock()

    def lanes():
        from backend.storage import board_order
        labels = board_order.read_lane_labels(server.DATA_DIR)
        gone = set(board_order.read_deleted_builtin_lanes(server.DATA_DIR))
        names = {stage: name for stage, name in board_order.BUILTIN_STAGE_NAMES.items() if stage not in gone and stage != "test"}
        names.update((lane["id"], lane["name"]) for lane in board_order.read_custom_lanes(server.DATA_DIR))
        names = {stage: labels.get(stage) or name for stage, name in names.items()}
        done = {"done"} | {stage for stage, name in names.items() if name.strip().lower() in ("done", "completed", "closed")}
        return names, done

    @lru_cache(maxsize=4)
    def build(_where, _cases, _users, _minute):
        from backend.storage.case_store import is_maintenance_report
        now = server.chicago_now()
        today = now.date()
        cases = [c for c in server.load_cases() if not server.is_testing(c)]
        names, done = lanes()
        active = [c for c in cases if home_overview.on_board(c, server.chicago_date_str, is_maintenance_report)]
        roster = server._agent_roster()
        return {
            "generated_at": now.isoformat(),
            "board": home_overview.board(active, names, done),
            "attention": home_overview.attention(active, now, server._home_timestamp, lambda c: server.agent_person(c, roster)[2], done),
            "closed_today": sum(str(c.get("status") or "").lower() in home_overview.CLOSED
                                and server.chicago_date_str(c.get("closed_at")) == today.isoformat() for c in cases),
            "week": home_overview.week(cases, today, server.case_local_date),
            "findings": home_overview.findings(cases, today, server.case_local_date),
        }

    def shift():
        from backend.core import shift_manager
        from backend.storage import shift_store
        state = shift_store.get_on_shift_state()
        return {"name": shift_manager.get_current_shift_name() if state["active_shifts"] else "",
                "people": [{"id": str(u["id"]), "name": str(u.get("name") or u.get("username") or "")} for u in state["on_duty_users"]]}

    @app.route("/api/home/overview")
    def api_home_overview():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        pages = server._current_allowed_pages()
        if "cases" not in pages:
            return jsonify({"error": "You do not have access to cases."}), 403
        versions = [server.kurtex_db.get_version(key, server.DATA_DIR) for key in ("cases_version", "users_version")]
        minute = int(time.time() // 60)
        version = f"{versions[0]}.{versions[1]}.{minute}"
        if request.args.get("since") == version:
            return jsonify({"unchanged": True, "version": version})
        # People who open Home at the same moment share one calculation.
        with building:
            data = dict(build(str(server.DATA_DIR), *versions, minute))
        if "kurtex_intelligence" not in pages:
            data["findings"] = None
        try:
            data["shift"] = shift()
        except Exception:
            server.logger.exception("Shift state unavailable for Home")
            data["shift"] = None
        return jsonify({**data, "version": version})

    return api_home_overview
