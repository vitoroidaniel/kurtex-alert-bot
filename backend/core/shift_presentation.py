"""Shared shift roster HTTP payload."""
from backend.core.app_time import chicago_now

_SHIFT_TIMEZONES = [
    "America/Chicago",
    "America/New_York",
    "America/Denver",
    "America/Los_Angeles",
    "Europe/Chisinau",
    "UTC",
]


def shifts_payload(actor,roster,*,shift_name):
    state = roster.get_on_shift_state()
    on_duty_set = set(state["on_duty_user_ids"])
    user_shift_map: dict[int, list[str]] = {}
    for s in state["shifts"]:
        for uid in s.get("user_ids") or []:
            user_shift_map.setdefault(uid, []).append(s["id"])
    users_out = []
    for u in sorted(
        roster.get_all_user_dicts(),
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
        "current_shift_name": shift_name(state),
        "using_fallback": state["using_fallback"],
        "has_configured_shifts": state["has_configured_shifts"],
        "can_manage": actor["role"] in ("developer", "super_admin"),
        "server_time_chicago": chicago_now().strftime("%Y-%m-%d %H:%M %Z"),
        "timezones": _SHIFT_TIMEZONES,
    }


from api.routes.shifts import register as _register_shifts
api_shifts, api_shift_item, api_shift_user_assignments, api_shifts_on_duty = _register_shifts(app, _shifts_actor, _shifts_payload, chicago_now)

from api.routes.bot_operations import register as _register_bot_operations
(api_bot_health, api_agent_cases_fast) = _register_bot_operations(app, lambda: DATA_DIR, lambda role: _website_role(role), lambda case: serialize_case(case))


from api.routes.support import register as _register_support
(_feedback_actor, _feedback_thread_access, _feedback_csrf_error, api_dashboard_support_insights, api_dashboard_release_notes, api_support_private_notes, api_support_private_note_update, api_support_private_note_file, api_bot_feedback_mine, api_bot_feedback_messages, api_bot_feedback_media, api_bot_feedback_list, api_bot_feedback_item) = _register_support(app, logger, lambda: DATA_DIR, lambda role: _website_role(role), lambda: _current_allowed_pages(), lambda: bool(CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN), lambda *args, **kwargs: _cf_ai(*args, **kwargs), lambda: BOT_TOKEN)
