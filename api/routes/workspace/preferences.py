"""Live Board preferences: explicit request and domain dependencies."""
from __future__ import annotations
from flask import jsonify
from flask import request
from backend.core.app_time import utc_now


def register_preferences(*,
    app,
    get_quick_replies,
    get_workspace_board_prefs,
    manage_shared_workspace_view,
    save_case_reads,
    save_quick_replies,
    save_workspace_board_prefs,
    _data_dir,
    _can_view_live_activity,
    _workspace_actor,
    _workspace_actor_read,
    _normalize_quick_replies,
):
    @app.route("/api/workspace/quick-replies", methods=["GET", "PUT"])
    def api_workspace_quick_replies():
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify({
                "ok": True,
                "quick_replies": get_quick_replies(actor["id"], data_dir=_data_dir()),
            })
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid quick replies payload."}), 400
        if data.get("reset") is True:
            save_quick_replies(actor["id"], None, data_dir=_data_dir())
            return jsonify({"ok": True, "quick_replies": None})
        try:
            cleaned = _normalize_quick_replies(data.get("quick_replies"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        saved = save_quick_replies(actor["id"], cleaned, data_dir=_data_dir())
        return jsonify({"ok": True, "quick_replies": saved})

    @app.route("/api/workspace/read-state", methods=["POST"])
    def api_workspace_read_state():
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid read state payload."}), 400
        default_ts = utc_now().isoformat()
        updates = {}
        raw_reads = data.get("reads")
        if isinstance(raw_reads, dict):
            for cid, ts in list(raw_reads.items())[:300]:
                key = str(cid or "").strip()[:120]
                if key:
                    val = str(ts or "").strip()[:64] or default_ts
                    updates[key] = val
        elif data.get("case_id"):
            key = str(data.get("case_id") or "").strip()[:120]
            val = str(data.get("seen_at") or "").strip()[:64] or default_ts
            if key:
                updates[key] = val
        if not updates:
            return jsonify({"error": "Choose at least one case to mark as read."}), 400
        merged = save_case_reads(actor["id"], updates, data_dir=_data_dir())
        return jsonify({"ok": True, "case_reads": merged})


    @app.route("/api/workspace/preferences", methods=["GET", "PUT"])
    def api_workspace_preferences():
        """Read or update per-user Live Board UI, alerts, AI, toolbar & saved views preferences."""
        if request.method == "GET":
            actor, error = _workspace_actor_read()
            if error:
                return error
            return jsonify({
                "ok": True,
                "preferences": get_workspace_board_prefs(actor["id"], data_dir=_data_dir()),
            })
        actor, error = _workspace_actor()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid workspace preferences payload."}), 400
        saved = save_workspace_board_prefs(
            actor["id"],
            data,
            data_dir=_data_dir(),
            owner_name=str(actor.get("name") or actor.get("first_name") or ""),
        )
        return jsonify({
            "ok": True,
            "preferences": saved,
        })

    @app.route("/api/workspace/shared-views/<view_id>", methods=["PUT", "DELETE"])
    def api_workspace_shared_view(view_id):
        """Allow creator or manager/developer to edit, unshare, or delete a shared filter."""
        actor, error = _workspace_actor()
        if error:
            return error
        is_mgr = _can_view_live_activity(actor)
        if request.method == "DELETE":
            status, shared_views = manage_shared_workspace_view(
                view_id,
                actor_id=str(actor["id"]),
                is_manager=is_mgr,
                delete=True,
                data_dir=_data_dir(),
            )
        else:
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({"error": "Invalid shared view payload."}), 400
            status, shared_views = manage_shared_workspace_view(
                view_id,
                actor_id=str(actor["id"]),
                is_manager=is_mgr,
                delete=False,
                updates=data,
                data_dir=_data_dir(),
            )
        if status == "not_found":
            return jsonify({"error": "Shared filter not found."}), 404
        if status == "forbidden":
            return jsonify({"error": "Only the filter creator or a manager/developer can modify this shared filter."}), 403
        if status == "invalid":
            return jsonify({"error": "Invalid shared filter details."}), 400
        return jsonify({
            "ok": True,
            "shared_views": shared_views,
            "preferences": get_workspace_board_prefs(actor["id"], data_dir=_data_dir()),
        })

    return (
        api_workspace_quick_replies,
        api_workspace_read_state,
        api_workspace_preferences,
        api_workspace_shared_view,
    )
