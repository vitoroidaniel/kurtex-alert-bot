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
