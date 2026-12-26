"""Live Board order, lane, category and bulk management endpoints."""
from flask import jsonify, request
from backend.storage.board_order import (OrderConflict, add_custom_lane, delete_custom_lane, read_custom_lanes, read_deleted_builtin_lanes, read_expense_types, read_issue_categories, read_lane_colors, read_lane_labels, read_order, rename_lane, reset_order, restore_deleted_builtin_lanes, save_expense_types, save_issue_categories, save_order)
from backend.core.expense_options import DEFAULT_EXPENSE_TYPE, MANAGERS, change_options
from backend.storage.case_store import clear_live_board_cases, close_all_live_board_cases


def register(app, _data_dir, _workspace_actor, _workspace_actor_read):
    @app.route("/api/workspace/order", methods=["GET", "PUT"])
    def api_workspace_order():
        """Shared manual card ordering with revision conflicts and role checking."""
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify({
                "order": read_order(_data_dir()),
                "custom_lanes": read_custom_lanes(_data_dir()),
                "deleted_builtin_lanes": read_deleted_builtin_lanes(_data_dir()),
                "lane_labels": read_lane_labels(_data_dir()),
                "lane_colors": read_lane_colors(_data_dir()),
                "issue_categories": read_issue_categories(_data_dir()),
                "expense_types": read_expense_types(_data_dir()),
            })
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Provide a card order."}), 400
        try:
            result = save_order(
                data.get("group"),
                data.get("ids"),
                data.get("version"),
                actor["id"],
                manager=actor["role"] in ("developer", "super_admin"),
                data_dir=_data_dir(),
            )
            return jsonify({"order": result})
        except OrderConflict as exc:
            return jsonify({"error": str(exc), "order": read_order(_data_dir())}), 409
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/workspace/order/reset", methods=["POST"])
    def api_workspace_order_reset():
        actor, error = _workspace_actor()
        if error:
            return error
        if actor["role"] not in ("developer", "super_admin"):
            return jsonify({"error": "Only managers and developers can reset board card ordering."}), 403
        return jsonify({"ok": True, "order": reset_order(_data_dir())})

    @app.route("/api/workspace/board/close-all", methods=["POST"])
    def api_workspace_board_close_all():
        actor, error = _workspace_actor()
        if error:
            return error
        if actor["role"] not in ("developer", "super_admin"):
            return jsonify({"error": "Only managers and developers can bulk-close the Live Board."}), 403
        data = request.get_json(silent=True) or {}
        if data.get("confirm") is not True:
            return jsonify({"error": "Confirmation is required to bulk-close Live Board cards."}), 400
        try:
            res = close_all_live_board_cases(actor, scope=str(data.get("scope") or "active"))
            return jsonify({"ok": True, **res})
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/workspace/board/clear", methods=["POST"])
    def api_workspace_board_clear():
        actor, error = _workspace_actor()
        if error:
            return error
        if actor["role"] != "developer":
            return jsonify({"error": "Only developers can delete all Live Board cards."}), 403
        data = request.get_json(silent=True) or {}
        if data.get("confirm") is not True:
            return jsonify({"error": "Confirmation is required before deleting Live Board cards."}), 400
        try:
            res = clear_live_board_cases(actor, scope=str(data.get("scope") or "active"))
            return jsonify({"ok": True, **res})
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/workspace/lanes", methods=["GET", "POST", "PATCH", "DELETE"])
    def api_workspace_lanes():
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify({
                "ok": True,
                "lanes": read_custom_lanes(_data_dir()),
                "deleted_builtin_lanes": read_deleted_builtin_lanes(_data_dir()),
                "lane_labels": read_lane_labels(_data_dir()),
                "lane_colors": read_lane_colors(_data_dir()),
            })
        actor, error = _workspace_actor()
        if error:
            return error
        if actor.get("role") not in ("developer", "super_admin", "admin", "manager"):
            return jsonify({"error": "Only managers and developers can edit board lanes."}), 403
        data = request.get_json(silent=True) or {}
        if request.method == "DELETE":
            try:
                remaining = delete_custom_lane(data.get("lane_id") or "", data_dir=_data_dir())
                return jsonify({
                    "ok": True,
                    "custom_lanes": remaining,
                    "deleted_builtin_lanes": read_deleted_builtin_lanes(_data_dir()),
                })
            except LookupError as exc:
                return jsonify({"error": str(exc)}), 404
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        if request.method == "PATCH":
            try:
                res = rename_lane(
                    data.get("lane_id") or "",
                    data.get("name"),
                    color=data.get("color"),
                    reset=bool(data.get("reset")),
                    data_dir=_data_dir(),
                )
                return jsonify({"ok": True, **res})
            except LookupError as exc:
                return jsonify({"error": str(exc)}), 404
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        try:
            res = add_custom_lane(data.get("name"), actor["id"], color=data.get("color") or "#7c3aed", data_dir=_data_dir())
            return jsonify({"ok": True, **res}), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/workspace/lanes/restore", methods=["POST"])
    def api_workspace_lanes_restore():
        actor, error = _workspace_actor()
        if error:
            return error
        if actor.get("role") not in ("developer", "super_admin", "admin", "manager"):
            return jsonify({"error": "Only managers and developers can edit board lanes."}), 403
        data = request.get_json(silent=True) or {}
        remaining_deleted = restore_deleted_builtin_lanes(data.get("lane_id"), data_dir=_data_dir())
        return jsonify({
            "ok": True,
            "custom_lanes": read_custom_lanes(_data_dir()),
            "deleted_builtin_lanes": remaining_deleted,
        })

    @app.route("/api/workspace/lanes/<path:lane_id>", methods=["PATCH", "DELETE"])
    def api_workspace_lane_manage(lane_id):
        actor, error = _workspace_actor()
        if error:
            return error
        if actor.get("role") not in ("developer", "super_admin", "admin", "manager"):
            return jsonify({"error": "Only managers and developers can edit board lanes."}), 403
        if request.method == "PATCH":
            data = request.get_json(silent=True) or {}
            try:
                res = rename_lane(
                    lane_id,
                    data.get("name"),
                    color=data.get("color"),
                    reset=bool(data.get("reset")),
                    data_dir=_data_dir(),
                )
                return jsonify({"ok": True, **res})
            except LookupError as exc:
                return jsonify({"error": str(exc)}), 404
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
        try:
            remaining = delete_custom_lane(lane_id, data_dir=_data_dir())
            return jsonify({
                "ok": True,
                "custom_lanes": remaining,
                "deleted_builtin_lanes": read_deleted_builtin_lanes(_data_dir()),
            })
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/workspace/categories", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def api_workspace_issue_categories():
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify({
                "ok": True,
                "categories": read_issue_categories(_data_dir()),
                "can_manage": actor.get("role") in ("developer", "super_admin", "admin", "manager"),
            })
        actor, error = _workspace_actor()
        if error:
            return error
        if actor.get("role") not in ("developer", "super_admin", "admin", "manager"):
            return jsonify({"error": "Only managers and developers can customize issue categories."}), 403
        data = request.get_json(silent=True) or {}
        current = read_issue_categories(_data_dir())
        if request.method == "PUT" and isinstance(data.get("categories"), list):
            updated = save_issue_categories(data["categories"], data_dir=_data_dir())
            return jsonify({"ok": True, "categories": updated})
        if request.method == "POST":
            name = " ".join(str(data.get("name") or "").split()).strip()[:64]
            if not name:
                return jsonify({"error": "Enter a category name."}), 400
            if any(c.casefold() == name.casefold() for c in current):
                return jsonify({"error": "That category already exists."}), 400
            next_list = list(current)
            if next_list and next_list[-1].lower() in ("other / general", "other", "general"):
                next_list.insert(len(next_list) - 1, name)
            else:
                next_list.append(name)
            updated = save_issue_categories(next_list, data_dir=_data_dir())
            return jsonify({"ok": True, "categories": updated})
        if request.method == "PATCH":
            old_name = " ".join(str(data.get("old_name") or "").split()).strip()
            new_name = " ".join(str(data.get("new_name") or data.get("name") or "").split()).strip()[:64]
            if not old_name or not new_name:
                return jsonify({"error": "Enter a valid category name."}), 400
            next_list = [new_name if c.casefold() == old_name.casefold() else c for c in current]
            updated = save_issue_categories(next_list, data_dir=_data_dir())
            return jsonify({"ok": True, "categories": updated})
        if request.method == "DELETE":
            target = " ".join(str(data.get("name") or "").split()).strip()
            if not target:
                return jsonify({"error": "Choose a category to delete."}), 400
            next_list = [c for c in current if c.casefold() != target.casefold()]
            if not next_list:
                return jsonify({"error": "At least one category must remain in the list."}), 400
            updated = save_issue_categories(next_list, data_dir=_data_dir())
            return jsonify({"ok": True, "categories": updated})
        return jsonify({"ok": True, "categories": current})

    @app.route("/api/workspace/expense-types", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def api_workspace_expense_types():
        actor, error = _workspace_actor_read() if request.method == "GET" else _workspace_actor()
        if error:
            return error
        options = read_expense_types(_data_dir())
        if request.method == "GET":
            return jsonify({"ok": True, "expense_types": options, "default_type": DEFAULT_EXPENSE_TYPE, "can_manage": actor.get("role") in MANAGERS})
        if actor.get("role") not in MANAGERS:
            return jsonify({"error": "Only managers and developers can customize shop / repair options."}), 403
        data = request.get_json(silent=True)
        try:
            changed = change_options(options, request.method, data if isinstance(data, dict) else {})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        added = {"added": " ".join(str(data["name"]).split()).strip()[:64]} if request.method == "POST" else {}
        return jsonify({"ok": True, "expense_types": save_expense_types(changed, data_dir=_data_dir()), "default_type": DEFAULT_EXPENSE_TYPE, **added})

    return (api_workspace_order, api_workspace_order_reset, api_workspace_board_close_all, api_workspace_board_clear, api_workspace_lanes, api_workspace_lanes_restore, api_workspace_lane_manage, api_workspace_issue_categories,)
