"""One request for the whole Home page."""
import threading
import time
from functools import lru_cache

from flask import jsonify, request, session

from backend.core import home_overview


def register(app, logger, *, scope, allowed_pages, versions, load_cases, is_testing, maintenance_report, lanes, roster,
             agent_person, now, date_of, timestamp, case_date, shift):
    """lanes() -> (labels by custom or built-in stage, deleted built-in stages, custom lanes, built-in names)."""
    building = threading.Lock()

    def board_lanes():
        labels, gone, custom, builtin = lanes()
        names = {stage: name for stage, name in builtin.items() if stage not in gone and stage != "test"}
        names.update((lane["id"], lane["name"]) for lane in custom)
        names = {stage: labels.get(stage) or name for stage, name in names.items()}
        done = {"done"} | {stage for stage, name in names.items() if name.strip().lower() in ("done", "completed", "closed")}
        return names, done

    @lru_cache(maxsize=4)
    def build(_where, _cases, _users, _minute):
        moment = now()
        today = moment.date()
        cases = [c for c in load_cases() if not is_testing(c)]
        names, done = board_lanes()
        active = [c for c in cases if home_overview.on_board(c, date_of, maintenance_report)]
        people = roster()
        return {
            "generated_at": moment.isoformat(),
            "board": home_overview.board(active, names, done),
            "attention": home_overview.attention(active, moment, timestamp, lambda c: agent_person(c, people)[2], done),
            "closed_today": sum(str(c.get("status") or "").lower() in home_overview.CLOSED
                                and date_of(c.get("closed_at")) == today.isoformat() for c in cases),
            "week": home_overview.week(cases, today, case_date),
            "findings": home_overview.findings(cases, today, case_date),
        }

    @app.route("/api/home/overview")
    def api_home_overview():
        if not session.get("user"):
            return jsonify({"error": "unauthorized"}), 401
        pages = allowed_pages()
        if "cases" not in pages:
            return jsonify({"error": "You do not have access to cases."}), 403
        cases_version, users_version = versions()
        minute = int(time.time() // 60)
        version = f"{cases_version}.{users_version}.{minute}"
        if request.args.get("since") == version:
            return jsonify({"unchanged": True, "version": version})
        # People who open Home at the same moment share one calculation.
        with building:
            data = dict(build(scope(), cases_version, users_version, minute))
        if "kurtex_intelligence" not in pages:
            data["findings"] = None
        try:
            data["shift"] = shift()
        except Exception:
            logger.exception("Shift state unavailable for Home")
            data["shift"] = None
        return jsonify({**data, "version": version})

    return api_home_overview
