"""Live Board agents: explicit request and domain dependencies."""
from __future__ import annotations
from flask import jsonify
from backend.storage import shift_store


def register_agents(*,
    app,
    _website_role,
    get_all_user_dicts,
    read_custom_lanes,
    read_deleted_builtin_lanes,
    read_issue_categories,
    read_lane_colors,
    read_lane_labels,
    get_case_reads,
    get_quick_replies,
    get_workspace_board_prefs,
    _data_dir,
    _workspace_actor_read,
):
    @app.route("/api/workspace/agents")
    def api_workspace_agents():
        """Small, authenticated assignment roster; no role administration data."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        all_users = get_all_user_dicts()
        shift_managed_ids = {
            str(u["id"])
            for u in all_users
            if isinstance(u, dict) and u.get("id") is not None and u.get("role") in ("agent", "super_admin")
        }
        agents = sorted(
            (
                {
                    "id": u["id"],
                    "name": u["name"],
                    "username": u.get("username", ""),
                    "role": _website_role(u.get("role")),
                    "photo_url": str(u.get("photo_url") or "").strip()
                    or (f"/api/avatar/{u['id']}" if str(u.get("id") or "").isdigit() else ""),
                }
                for u in all_users
                if u.get("role") in ("agent", "super_admin", "developer", "manager", "admin") and u.get("name")
            ),
            key=lambda a: a["name"].casefold(),
        )
        try:
            case_reads = get_case_reads(actor["id"], data_dir=_data_dir())
            quick_replies = get_quick_replies(actor["id"], data_dir=_data_dir())
            workspace_prefs = get_workspace_board_prefs(actor["id"], data_dir=_data_dir())
        except Exception:
            case_reads = {}
            quick_replies = None
            workspace_prefs = {}
        try:
            on_shift_state = shift_store.get_on_shift_state()
        except Exception:
            on_shift_state = {}
        on_duty_set = {str(uid) for uid in (on_shift_state.get("on_duty_user_ids") or [])}
        active_shifts = [
            {
                "id": str(s.get("id") or ""),
                "name": str(s.get("name") or ""),
                "start_time": str(s.get("start_time") or ""),
                "end_time": str(s.get("end_time") or ""),
            }
            for s in (on_shift_state.get("active_shifts") or [])
            if isinstance(s, dict)
        ]
        user_shift_names: dict[str, list[str]] = {}
        for s in (on_shift_state.get("active_shifts") or []):
            if not isinstance(s, dict):
                continue
            sname = str(s.get("name") or "").strip()
            for uid in (s.get("user_ids") or []):
                if sname:
                    user_shift_names.setdefault(str(uid), []).append(sname)
        for a in agents:
            uid = str(a.get("id") or "")
            a["on_duty"] = uid in on_duty_set
            a["shift_managed"] = uid in shift_managed_ids
            a["shift_names"] = user_shift_names.get(uid, [])
        return jsonify({
            "agents": agents,
            "has_configured_shifts": bool(on_shift_state.get("has_configured_shifts")),
            "using_shift_fallback": bool(on_shift_state.get("using_fallback", True)),
            "active_shifts": active_shifts,
            "current_user_id": actor["id"],
            "current_user_name": actor.get("name") or actor.get("first_name") or actor.get("username") or "",
            "current_user_role": actor.get("role", "agent"),
            "can_reassign_any": actor["role"] in ("developer", "super_admin"),
            "case_reads": case_reads,
            "quick_replies": quick_replies,
            "workspace_prefs": workspace_prefs,
            "custom_lanes": read_custom_lanes(_data_dir()),
            "deleted_builtin_lanes": read_deleted_builtin_lanes(_data_dir()),
            "lane_labels": read_lane_labels(_data_dir()),
            "lane_colors": read_lane_colors(_data_dir()),
            "issue_categories": read_issue_categories(_data_dir()),
        })

    return (
        api_workspace_agents,
    )
