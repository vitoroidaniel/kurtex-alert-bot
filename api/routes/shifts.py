"""Shift route registration; storage and permission checks are unchanged."""
from flask import jsonify, request


def register(app, _shifts_actor, _shifts_payload, chicago_now):
    @app.route("/api/shifts", methods=["GET", "POST"])
    def api_shifts():
        is_write = request.method == "POST"
        actor, error = _shifts_actor(write=is_write)
        if error:
            return error
        if not is_write:
            return jsonify(_shifts_payload(actor))

        from backend.storage import shift_store
        data = request.get_json(silent=True)
        if not isinstance(data,dict):
            return jsonify({"error":"Invalid shift payload."}),400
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
        data = request.get_json(silent=True)
        if not isinstance(data,dict):
            return jsonify({"error":"Invalid shift payload."}),400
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
        data = request.get_json(silent=True)
        if not isinstance(data,dict):
            return jsonify({"error":"Invalid shift payload."}),400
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



    return api_shifts, api_shift_item, api_shift_user_assignments, api_shifts_on_duty
