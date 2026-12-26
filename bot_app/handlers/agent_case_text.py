"""How a case and the case list look in Telegram, and who may use them."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from backend.core.app_time import chicago_timestamp
from bot_app.storage import has_role
from bot_app.telegram_utils import esc_html, format_age_short


CASES_PER_PAGE = 5
COMPACT_CASES_PER_PAGE = 10


def _is_admin(user_id: int) -> bool:
    return has_role(user_id, "agent", "super_admin", "developer")


def _fmt_dt(iso) -> str:
    if not iso:
        return "—"
    try:
        dt = chicago_timestamp(iso)
        return dt.strftime("%b %d %H:%M") if dt else str(iso)[:16]
    except Exception:
        return str(iso)[:16]


def _inactive_bot_case_text(case: dict | None) -> str:
    if case and case.get("status") == "reported":
        return "This case was already reported and moved to Live Board."
    return "This case is no longer active."


def _can_close_in_telegram(case: dict | None, agent_id: int) -> bool:
    return bool(
        case
        and not case.get("telegram_closed_at")
        and not case.get("closed_at")
        and (
            case.get("status") == "assigned"
            or (
                case.get("status") == "reported"
                and not case.get("board_hidden")
                and str(case.get("agent_id")) == str(agent_id)
            )
        )
    )


def _active_case_text(case: dict, index: int | None = None, total: int | None = None) -> str:
    badge = "⏳ <b>Current Case</b>"
    if index is not None and total is not None:
        badge = f"{badge} ({index}/{total})"
    opened = _fmt_dt(case.get("opened_at"))
    age = format_age_short(case.get("opened_at"))
    age_part = f" ({esc_html(age)})" if age else ""
    issue = (case.get("description") or "—")[:200]
    return (
        f"{badge}\n\n"
        f"⏱ <b>Opened:</b> {esc_html(opened)}{age_part}\n"
        f"📌 <b>Group:</b> {esc_html(case.get('group_name'))}\n"
        f"👤 <b>Reported by:</b> {esc_html(case.get('driver_name'))}\n"
        f"📝 <b>Issue:</b> {esc_html(issue)}"
    )


def _active_case_keyboard(case_id: str, status: str = "assigned") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Solve",    callback_data=f"close_ask|{case_id}"),
        InlineKeyboardButton("📋 Report",   callback_data=f"solve|{case_id}"),
        InlineKeyboardButton("🔁 Reassign", callback_data=f"reassign_{case_id}"),
    ]])


def _mycases_nav_keyboard(
    flt: str,
    page: int,
    total_pages: int,
    counts: dict,
    *,
    view: str = "cards",
    top_rows: list[list[InlineKeyboardButton]] | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = list(top_rows or [])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("← Prev", callback_data=f"mycases_page|{flt}|{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="mycases_noop"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("Next →", callback_data=f"mycases_page|{flt}|{page + 1}"))
    if nav:
        rows.append(nav)

    toggle_btn = (
        InlineKeyboardButton("🗂 Card View", callback_data=f"mycases_view|cards|{flt}|0")
        if view == "compact"
        else InlineKeyboardButton("📄 Compact List", callback_data=f"mycases_view|compact|{flt}|0")
    )
    rows.append([
        toggle_btn,
        InlineKeyboardButton("🗑 Clear from chat", callback_data="mycases_clear"),
    ])
    return InlineKeyboardMarkup(rows)


def _compact_mycases_payload(
    flt: str,
    page: int,
    total_pages: int,
    counts: dict,
    batch: list[dict],
) -> tuple[str, InlineKeyboardMarkup]:
    filtered_total = counts["total"]
    offset = page * COMPACT_CASES_PER_PAGE
    lines = [
        f"📋 <b>Your Active Cases (Compact)</b> — Page {page + 1}/{total_pages}",
        f"Total: <b>{counts['total']}</b> · Pick a # to open:",
        "",
    ]
    pick_buttons: list[InlineKeyboardButton] = []
    for pos, case in enumerate(batch, start=1):
        global_num = offset + pos
        age = format_age_short(case.get("opened_at"))
        age_part = f" · {esc_html(age)}" if age else ""
        issue = (case.get("description") or "—").replace("\n", " ")[:48]
        lines.append(
            f"<b>{global_num}.</b> ⏳ <b>{esc_html(case.get('group_name'))}</b> — "
            f"{esc_html(case.get('driver_name'))}{age_part}\n"
            f"     <i>{esc_html(issue)}</i>"
        )
        pick_buttons.append(InlineKeyboardButton(str(global_num), callback_data=f"mycases_open|{case['id']}"))
    lines.append(f"\nShowing {offset + 1}–{offset + len(batch)} of {filtered_total}")

    top_rows = [pick_buttons[i:i + 5] for i in range(0, len(pick_buttons), 5)]
    kb = _mycases_nav_keyboard(flt, page, total_pages, counts, view="compact", top_rows=top_rows)
    return "\n".join(lines), kb
