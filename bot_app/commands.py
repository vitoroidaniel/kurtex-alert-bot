"""General Telegram commands: start, help, web login, shifts and unassigned cases."""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest

from backend.core.app_time import CENTRAL_TIMEZONE_LABEL, chicago_timestamp
from bot_app.handlers.admin_handler import _is_main_admin
from bot_app.handlers.alert_handler import TRIGGER_WORDS
from bot_app.storage import (
    add_user, async_get_untouched_unassigned_cases, get_current_shift_name, get_on_shift_state, get_user, has_role,
)
from bot_app.telegram_utils import esc_html, safe_reply_text


logger = logging.getLogger(__name__)
BOT_NAME = "Kurtex Alert Bot"
BOT_TAGLINE = "Truck Maintenance Command Center"


def with_typing(fn):
    """Run command directly without burning a blocking sendChatAction round-trip."""
    async def wrapper(update: Update, ctx):
        return await fn(update, ctx)
    wrapper.__name__ = fn.__name__
    return wrapper


def _web_code_data_dir():
    return Path(os.getenv("DATA_DIR", "/app/data"))


async def cleanup_web_code_messages(ctx):
    from bot_app.storage import due_messages, forget_message
    path = _web_code_data_dir()
    for chat_id, message_id in await asyncio.to_thread(due_messages, path):
        try:
            await ctx.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except BadRequest as exc:
            if "message to delete not found" not in str(exc).lower() and "message can't be deleted" not in str(exc).lower():
                logger.warning("Could not delete expired web sign-in message")
                continue
        except Exception:
            logger.warning("Temporary web sign-in message cleanup failure")
            continue
        await asyncio.to_thread(forget_message, path, chat_id, message_id)


async def cmd_weblogin(update: Update, ctx):
    user = update.effective_user
    if not user or not await asyncio.to_thread(get_user, user.id):
        await update.message.reply_text("This account is not authorized for Kurtex.")
        return
    from bot_app.storage import issue_code, track_message
    path = _web_code_data_dir()
    code = await asyncio.to_thread(issue_code, path, user.id)
    msg = await update.message.reply_text(
        "🔐 <b>Kurtex sign-in</b>\n\n"
        f"<code>{code}</code>\n\n"
        "Valid for 5 minutes · Single use\n"
        "This message will be deleted automatically. Never share your code.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Copy code", copy_text=CopyTextButton(code))]])
    )
    await asyncio.to_thread(track_message, path, msg.chat_id, msg.message_id)


@with_typing
async def cmd_start(update: Update, ctx):
    if getattr(ctx, 'args', None) == ['weblogin']:
        return await cmd_weblogin(update, ctx)
    user = update.effective_user
    stored = await asyncio.to_thread(get_user, user.id)
    if not stored:
        name = f"{user.first_name} {user.last_name or ''}".strip()
        await asyncio.to_thread(add_user, user.id, name, user.username or "", "agent")
        stored = await asyncio.to_thread(get_user, user.id)

    role = stored["role"] if stored else "agent"
    await safe_reply_text(
        update.message,
        f"👋 Welcome to <b>{esc_html(BOT_NAME)}!</b>\n\n"
        f"<i>{esc_html(BOT_TAGLINE)}</i>\n\n"
        f"You're registered as <b>{esc_html(role)}</b>.\n\n"
        "/mycases — Manage your active cases\n"
        "/shifts — See who is on duty\n"
        "/help — All commands",
    )


@with_typing
async def cmd_shifts(update: Update, ctx):
    state = await asyncio.to_thread(get_on_shift_state)
    shift_name = await asyncio.to_thread(get_current_shift_name)
    on_shift = state["on_duty_users"]
    all_shifts = state["shifts"]

    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    lines = [f"🕒 <b>Current Shift:</b> {esc_html(shift_name)}\n"]

    if on_shift:
        lines.append("<b>On duty (receiving alerts):</b>")
        for a in on_shift:
            uname = f" (@{esc_html(a['username'])})" if a.get("username") else ""
            lines.append(f"  • {esc_html(a['name'])}{uname}")
    elif not state["has_configured_shifts"]:
        lines.append(
            "No shifts configured yet in Kurtex Desktop. All agents/admins receive alerts."
        )
    else:
        lines.append("No agents assigned to an active shift right now. Fallback notifies all admins.")

    if all_shifts:
        lines.append("\n<b>Configured Shifts:</b>")
        active_ids = {s["id"] for s in state["active_shifts"]}
        for s in all_shifts:
            status_icon = "🟢" if s["id"] in active_ids else ("⚪️" if s["enabled"] else "⏸")
            days_str = ", ".join(day_names[d] for d in s["days"] if 0 <= d < 7)
            lines.append(
                f"{status_icon} <b>{esc_html(s['name'])}</b> "
                f"({esc_html(s['start_time'])}–{esc_html(s['end_time'])}, {esc_html(s['timezone'])})\n"
                f"   Days: {esc_html(days_str)} · Assigned: {len(s.get('user_ids') or [])}"
            )

    await safe_reply_text(update.message, "\n".join(lines))


@with_typing
async def cmd_unassigned(update: Update, ctx):
    """Show untouched, still-unassigned cases with a fresh Assign button."""
    cases = await async_get_untouched_unassigned_cases()
    if not cases:
        await safe_reply_text(update.message, "No untouched unassigned cases.", parse_mode=None)
        return

    limit = 20
    shown = cases[:limit]
    await safe_reply_text(
        update.message,
        f"Unassigned untouched cases: {len(cases)}"
        + (f"\nShowing newest {limit}." if len(cases) > limit else ""),
        parse_mode=None,
    )

    for case in shown:
        case_id = case.get("id", "")
        opened_dt = chicago_timestamp(case.get("opened_at"))
        opened = opened_dt.strftime("%Y-%m-%d %H:%M") if opened_dt else ""
        text = (
            "🔔 <b>Unassigned Case</b>\n\n"
            f"<b>Group:</b> {esc_html(case.get('group_name'))}\n"
            f"<b>Driver:</b> {esc_html(case.get('driver_name'))}\n"
            f"<b>Issue:</b> {esc_html((case.get('description') or '—')[:300])}\n"
            f"<b>Opened:</b> {esc_html(opened or '—')} {esc_html(CENTRAL_TIMEZONE_LABEL)}"
        )
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Assign", callback_data=f"assign|{case_id}")
        ]])
        await safe_reply_text(update.message, text, reply_markup=kb)


@with_typing
async def cmd_help(update: Update, ctx):
    user = update.effective_user
    is_super = await asyncio.to_thread(_is_main_admin, user.id)
    is_dev = await asyncio.to_thread(has_role, user.id, "developer")
    words = "  ".join(TRIGGER_WORDS)

    text = (
        f"<b>{esc_html(BOT_NAME)}</b>\n<i>{esc_html(BOT_TAGLINE)}</i>\n\n"
        "📢 <b>Driver reporting</b> — post in driver group:\n"
        f"<code>{esc_html(words)}</code>\n\n"
        "<i>Example: #maintenance engine overheating, truck 42</i>\n\n"
        "<b>Agent commands:</b>\n"
        "/mycases — Active cases (paginated / compact list)\n"
        "/unassigned — Untouched unassigned cases\n"
        "/done — Today's closed cases\n"
        "/casehistory — Full history\n"
        "/mystats — Your stats\n"
        "/shifts — Shift roster\n"
    )
    if is_super:
        text += (
            "\n<b>Admin commands:</b>\n"
            "/alert — Broadcast an alert to all users\n"
            "/report — Daily summary\n"
            "/leaderboard — Weekly top performers\n"
            "/missed — Unhandled alerts\n"
            "/listusers — All users and roles\n"
            "/adduser — Add user by ID and role\n"
            "/removeuser — Remove a user\n"
            "/editrole — Change a user's role\n"
            "\n💡 <b>Tip:</b> Forward any message from a user to add them quickly.\n"
        )
    if is_dev and not is_super:
        text += (
            "\n<b>Developer commands:</b>\n"
            "/alert — Broadcast an alert to all users\n"
            "/listusers — All users and roles\n"
            "/adduser — Add user by ID and role\n"
            "/removeuser — Remove a user\n"
            "/editrole — Change a user's role\n"
            "\n💡 <b>Tip:</b> Forward any message from a user to add them quickly.\n"
        )
    text += "\n\nFor technical problems, use <b>Kurtex Dashboard → Report an Issue</b>."
    await safe_reply_text(update.message, text)
