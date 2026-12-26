"""handlers/agent_handler.py -- Fast, paginated active cases and safe solve/close workflows."""

from __future__ import annotations

import asyncio
import logging
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
)

from bot_app.storage import (
    async_close_case as close_case, async_get_case as get_case,
    async_get_cases_for_agent_today as get_cases_for_agent_today,
)
from bot_app.telegram_utils import concurrent_ack, esc_html, safe_edit_message_text, safe_reply_text
from bot_app.handlers.agent_case_text import (  # noqa: F401
    _active_case_keyboard, _active_case_text, _can_close_in_telegram, _fmt_dt, _inactive_bot_case_text, _is_admin,
)
from bot_app.handlers.agent_case_lists import (  # noqa: F401
    cb_hist_delete_chat, cb_histpage, cb_mycases_clear, cb_mycases_next_case, cb_mycases_open, cb_mycases_page,
    cb_mycases_view, cmd_casehistory, cmd_mycases, cmd_mystats,
)

logger = logging.getLogger(__name__)
_bot_ref = None  # kept for backward compatibility


# ── Compatibility stubs ───────────────────────────────────────────────────────

async def cb_solve_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    from bot_app.handlers.report_handler import cb_report_entry
    return await cb_report_entry(update, ctx)


async def cb_solve_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        await safe_edit_message_text(query, "Use /mycases to manage your cases.", parse_mode=None, reply_markup=None)


async def cb_solve_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        ctx.user_data.pop("solving_case_id", None)
        _clear_close_parts(ctx)
        case_id = query.data.split("|")[1]
        case = await get_case(case_id)
        if case and case.get("status") == "assigned":
            await safe_edit_message_text(
                query,
                _active_case_text(case),
                reply_markup=_active_case_keyboard(case["id"], case.get("status", "assigned")),
            )
        else:
            await safe_edit_message_text(query, _inactive_bot_case_text(case), parse_mode=None, reply_markup=None)


async def cmd_solve_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _clear_close_parts(ctx)
    ctx.user_data.pop("solving_case_id", None)
    ctx.user_data.pop("report_case_id", None)
    ctx.user_data.pop("report_handler", None)
    await safe_reply_text(update.message, "Cancelled. Use /mycases to see your cases.", parse_mode=None)
    return ConversationHandler.END


# ── Close — safe confirmation + replaced part numbers + Option 1 summary ─────

async def cb_close_ask(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Tap ✅ Solve -> shows case details with Close / Cancel buttons."""
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = query.data.split("|")[1]
        case = await get_case(case_id)

        if not _can_close_in_telegram(case, update.effective_user.id):
            await safe_edit_message_text(query, _inactive_bot_case_text(case), parse_mode=None, reply_markup=None)
            return ConversationHandler.END

        _clear_close_parts(ctx)
        ctx.user_data.pop("report_awaiting", None)
        await safe_edit_message_text(
            query,
            f"📋 <b>Close Case</b>\n\n"
            f"📌 <b>Group:</b> {esc_html(case.get('group_name'))}\n"
            f"👤 <b>Driver:</b> {esc_html(case.get('driver_name'))}\n"
            f"📝 <b>Issue:</b> {esc_html((case.get('description') or '—')[:200])}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Close",  callback_data=f"close_confirm|{case_id}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"close_cancel|{case_id}"),
            ]]),
        )
        return ConversationHandler.END


async def cb_close_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Ask about replaced parts BEFORE committing the close."""
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = query.data.split("|", 1)[1]
        case = await get_case(case_id)
        if not _can_close_in_telegram(case, update.effective_user.id):
            _clear_close_parts(ctx)
            await safe_edit_message_text(query, _inactive_bot_case_text(case), parse_mode=None, reply_markup=None)
            return
        ctx.user_data.pop("report_awaiting", None)
        ctx.user_data["close_parts_case_id"] = case_id
        await safe_edit_message_text(
            query,
            "<b>Before closing this case</b>\n\n"
            "Were any parts replaced?",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("Yes, parts replaced", callback_data=f"close_parts_yes|{case_id}"),
                    InlineKeyboardButton("No", callback_data=f"close_parts_no|{case_id}"),
                ],
                [InlineKeyboardButton("Cancel", callback_data=f"close_parts_cancel|{case_id}")],
            ]),
        )


def _clear_close_parts(ctx):
    ctx.user_data.pop("close_parts_case_id", None)


async def _show_remaining_after(agent_id: int, delay: int = 0):
    """Deprecated no-op kept for offline test monkeypatch compatibility (Option 1 replaces flood)."""
    return None


async def _finish_close(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    case_id: str,
    *,
    parts_replaced: bool,
    replaced_parts: list[str],
):
    """Persist close and confirm completion cleanly without extra navigation buttons."""
    case = await get_case(case_id)
    if not _can_close_in_telegram(case, update.effective_user.id):
        _clear_close_parts(ctx)
        message = _inactive_bot_case_text(case)
        if getattr(update, "callback_query", None):
            await safe_edit_message_text(update.callback_query, message, parse_mode=None, reply_markup=None)
        else:
            await safe_reply_text(update.message, message, parse_mode=None)
        return
    user = update.effective_user
    closer_id = user.id if user else case.get("agent_id")
    closer_name = (
        f"{user.first_name or ''} {user.last_name or ''}".strip()
        or (user.username if user else "")
        or case.get("agent_name")
        or "Telegram Bot"
    )
    try:
        saved = await close_case(
            case_id,
            notes=None,
            parts_replaced=parts_replaced,
            replaced_parts=replaced_parts,
            closed_by_id=closer_id,
            closed_by_name=closer_name,
        )
        if not saved or (saved.get("status") != "done" and not saved.get("telegram_closed_at")):
            raise RuntimeError("Case close was not saved")
    except Exception:
        logger.exception("Failed to close case %s with replacement details", case_id)
        message = "Could not save this case. Please try again from /mycases."
        if getattr(update, "callback_query", None):
            await safe_edit_message_text(update.callback_query, message, parse_mode=None, reply_markup=None)
        else:
            await safe_reply_text(update.message, message, parse_mode=None)
        _clear_close_parts(ctx)
        return

    _clear_close_parts(ctx)
    user_id = update.effective_user.id

    lines = [
        "✅ <b>Closed in Telegram. The report stays on the Live Board.</b>"
        if saved.get("status") == "reported" else "✅ <b>Case closed!</b>",
        "",
        f"📌 <b>Group:</b> {esc_html(case.get('group_name'))}",
        f"👤 <b>Driver:</b> {esc_html(case.get('driver_name'))}",
    ]
    if parts_replaced:
        part_text = esc_html(", ".join(replaced_parts)) if replaced_parts else "not provided"
        lines.append(f"🔧 <b>Replaced part #:</b> {part_text}")
    else:
        lines.append("🔧 <b>Parts replaced:</b> No")

    text = "\n".join(lines)
    if getattr(update, "callback_query", None):
        await safe_edit_message_text(update.callback_query, text, reply_markup=None)
    else:
        await safe_reply_text(update.message, text, reply_markup=None)
    await _show_remaining_after(user_id, 0)


async def cb_close_parts_yes(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = query.data.split("|", 1)[1]
        if ctx.user_data.get("close_parts_case_id") != case_id:
            await safe_edit_message_text(query, "This close step expired. Open the case again from /mycases.", parse_mode=None)
            return
        await safe_edit_message_text(
            query,
            "<b>Part numbers replaced</b>\n\n"
            "Send the actual part number(s) in your next message.\n"
            "Use one per line or separate multiple numbers with commas.\n\n"
            "Example: <code>AB-12345, 456789</code>\n\n"
            "Do not guess. If you do not have the number, use the button below.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Part # unavailable", callback_data=f"close_parts_skip|{case_id}")],
                [InlineKeyboardButton("Cancel", callback_data=f"close_parts_cancel|{case_id}")],
            ]),
        )


async def cb_close_parts_no(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = query.data.split("|", 1)[1]
        if ctx.user_data.get("close_parts_case_id") != case_id:
            await safe_edit_message_text(query, "This close step expired. Open the case again from /mycases.", parse_mode=None)
            return
        await _finish_close(update, ctx, case_id, parts_replaced=False, replaced_parts=[])


async def cb_close_parts_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = query.data.split("|", 1)[1]
        if ctx.user_data.get("close_parts_case_id") != case_id:
            await safe_edit_message_text(query, "This close step expired. Open the case again from /mycases.", parse_mode=None)
            return
        await _finish_close(update, ctx, case_id, parts_replaced=True, replaced_parts=[])


async def cb_close_parts_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        _clear_close_parts(ctx)
        case_id = query.data.split("|", 1)[1]
        case = await get_case(case_id)
        if case and case.get("status") == "assigned":
            await safe_edit_message_text(
                query,
                _active_case_text(case),
                reply_markup=_active_case_keyboard(case_id, case.get("status", "assigned")),
            )
        else:
            await safe_edit_message_text(query, _inactive_bot_case_text(case), parse_mode=None, reply_markup=None)


async def recv_close_parts_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Plain Telegram chat input for the optional replacement part numbers."""
    case_id = ctx.user_data.get("close_parts_case_id")
    if not case_id:
        return
    raw = (update.message.text or "").strip()
    numbers = [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]
    if (
        not numbers
        or len(numbers) > 20
        or any(len(part) > 80 for part in numbers)
        or len(raw) > 1600
    ):
        await safe_reply_text(
            update.message,
            "Please send 1-20 actual part numbers (max 80 characters each), "
            "separated by commas or new lines. Or select 'Part # unavailable'.",
            parse_mode=None,
        )
        return
    if any(part.casefold() in {"none", "no", "n/a", "unknown", "nu", "nimic", "-"} for part in numbers):
        await safe_reply_text(
            update.message,
            "Please enter actual part numbers, or select 'Part # unavailable' on the previous message.",
            parse_mode=None,
        )
        return
    await _finish_close(update, ctx, case_id, parts_replaced=True, replaced_parts=numbers)


async def cb_close_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        ctx.user_data.pop("solving_case_id", None)
        _clear_close_parts(ctx)
        case_id = query.data.split("|")[1]
        case = await get_case(case_id)
        if case and case.get("status") == "assigned":
            await safe_edit_message_text(
                query,
                _active_case_text(case),
                reply_markup=_active_case_keyboard(case["id"], case.get("status", "assigned")),
            )
        else:
            await safe_edit_message_text(query, _inactive_bot_case_text(case), parse_mode=None, reply_markup=None)


# ── /done ─────────────────────────────────────────────────────────────────────

async def cmd_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not await asyncio.to_thread(_is_admin, user.id):
        await safe_reply_text(update.message, "Not authorized.", parse_mode=None)
        return

    today_cases = await get_cases_for_agent_today(user.id)
    closed_today = [c for c in today_cases if c.get("status") == "done"]

    if not closed_today:
        await safe_reply_text(update.message, "No cases closed today yet.", parse_mode=None)
        return

    lines = [f"<b>Today's closed cases: {len(closed_today)}</b>\n"]
    for i, c in enumerate(closed_today, 1):
        note = f"\n   Note: {esc_html(c.get('notes'))}" if c.get("notes") else ""
        lines.append(
            f"{i}. {esc_html(c.get('driver_name'))} — {esc_html(c.get('group_name'))}\n"
            f"   Closed: {esc_html(_fmt_dt(c.get('closed_at')))}"
            f"{note}"
        )
    await safe_reply_text(update.message, "\n".join(lines))


async def cb_done_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = query.data.split("|")[1]
        case = await get_case(case_id)

        if not case:
            await safe_edit_message_text(query, "Case not found.", parse_mode=None, reply_markup=None)
            return ConversationHandler.END

        await safe_edit_message_text(
            query,
            f"📋 <b>Close Case</b>\n\n"
            f"📌 <b>Group:</b> {esc_html(case.get('group_name'))}\n"
            f"👤 <b>Driver:</b> {esc_html(case.get('driver_name'))}\n"
            f"📝 <b>Issue:</b> {esc_html((case.get('description') or '—')[:200])}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Close",  callback_data=f"close_confirm|{case_id}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"close_cancel|{case_id}"),
            ]]),
        )
        return ConversationHandler.END


# ── Backward-compat stubs ─────────────────────────────────────────────────────

async def cb_delete_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    case_id = query.data.split("|")[1]
    query.data = f"close_ask|{case_id}"
    return await cb_close_ask(update, ctx)


async def cb_delete_do(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        await safe_edit_message_text(query, "Cancelled.", parse_mode=None, reply_markup=None)


async def cb_delete_keep(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = query.data.split("|")[1]
        case = await get_case(case_id)
        if case and case.get("status") == "assigned":
            await safe_edit_message_text(
                query,
                _active_case_text(case),
                reply_markup=_active_case_keyboard(case["id"], case.get("status", "assigned")),
            )
        else:
            await safe_edit_message_text(query, _inactive_bot_case_text(case), parse_mode=None, reply_markup=None)


def get_solve_conversation():
    return ConversationHandler(
        entry_points=[
            CallbackQueryHandler(cb_done_pick, pattern=r"^done_pick\|"),
            CallbackQueryHandler(cb_close_ask, pattern=r"^close_ask\|"),
        ],
        states={},
        fallbacks=[CommandHandler("cancel", cmd_solve_cancel)],
        per_message=False,
        allow_reentry=True,
    )
