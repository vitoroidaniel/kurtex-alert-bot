"""Telegram commands that show an agent's cases, numbers and history."""
from __future__ import annotations

import asyncio

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from backend.core.app_time import chicago_date_str, today_str, week_start_str
from bot_app.storage import (
    async_get_agent_cases_page_data, async_get_all_cases_for_agent as get_all_cases_for_agent,
    async_get_case as get_case,
)
from bot_app.telegram_utils import (
    concurrent_ack, delete_messages_batch, esc_html, safe_edit_message_text, safe_reply_text, safe_send_message,
)
from bot_app.handlers.agent_case_text import (
    CASES_PER_PAGE, COMPACT_CASES_PER_PAGE, _active_case_keyboard, _active_case_text, _compact_mycases_payload,
    _fmt_dt, _inactive_bot_case_text, _is_admin, _mycases_nav_keyboard,
)


async def _send_mycases_page(
    bot,
    chat_id: int,
    ctx,
    flt: str = "all",
    page: int = 0,
    *,
    edit_query=None,
) -> None:
    if flt not in ("all", "assigned"):
        flt = "all"

    view = "compact" if ctx.user_data.get("mycases_view") == "compact" else "cards"
    per_page = COMPACT_CASES_PER_PAGE if view == "compact" else CASES_PER_PAGE

    old_ids = list(ctx.user_data.pop("mycases_msg_ids", []) or [])
    edit_msg_id = getattr(getattr(edit_query, "message", None), "message_id", None)
    can_edit_compact = bool(view == "compact" and edit_query is not None and edit_msg_id is not None)
    if can_edit_compact:
        delete_ids = [mid for mid in old_ids if mid != edit_msg_id]
    else:
        delete_ids = old_ids

    # Delete prior page messages concurrently with DB fetch + sending the new page.
    del_task = asyncio.create_task(delete_messages_batch(bot, chat_id, delete_ids)) if delete_ids else None
    try:
        counts, flt, total_pages, page, batch = await async_get_agent_cases_page_data(
            chat_id, status_filter=flt, page=page, per_page=per_page
        )
        if counts["total"] == 0:
            if can_edit_compact:
                await safe_edit_message_text(edit_query, "✅ No active cases. You are free!", parse_mode=None, reply_markup=None)
            else:
                await safe_send_message(bot, chat_id, "✅ No active cases. You are free!", parse_mode=None)
            return

        if view == "compact":
            text, kb = _compact_mycases_payload(flt, page, total_pages, counts, batch)
            if can_edit_compact:
                await safe_edit_message_text(edit_query, text, reply_markup=kb)
                ctx.user_data["mycases_msg_ids"] = [edit_msg_id]
            else:
                msg = await safe_send_message(bot, chat_id, text, reply_markup=kb)
                ctx.user_data["mycases_msg_ids"] = [msg.message_id] if msg else []
            return

        filtered_total = counts["total"]
        offset = page * CASES_PER_PAGE
        sent_ids: list[int] = []
        header = (
            f"📋 <b>Your Active Cases</b> — Page {page + 1}/{total_pages}\n"
            f"Total: <b>{counts['total']}</b>"
        )
        hdr_msg = await safe_send_message(bot, chat_id, header)
        if hdr_msg:
            sent_ids.append(hdr_msg.message_id)

        for idx, case in enumerate(batch, start=offset + 1):
            msg = await safe_send_message(
                bot,
                chat_id,
                _active_case_text(case, index=idx, total=filtered_total),
                reply_markup=_active_case_keyboard(case["id"], case.get("status", "assigned")),
            )
            if msg:
                sent_ids.append(msg.message_id)

        footer = f"Showing {offset + 1}–{offset + len(batch)} of {filtered_total} · Browse:"
        ftr_msg = await safe_send_message(
            bot,
            chat_id,
            footer,
            parse_mode=None,
            reply_markup=_mycases_nav_keyboard(flt, page, total_pages, counts, view="cards"),
        )
        if ftr_msg:
            sent_ids.append(ftr_msg.message_id)

        ctx.user_data["mycases_msg_ids"] = sent_ids[-30:]
    finally:
        if del_task is not None:
            await del_task


async def cmd_mycases(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not await asyncio.to_thread(_is_admin, user.id):
        await safe_reply_text(update.message, "Not authorized.", parse_mode=None)
        return
    bot = ctx.bot if ctx and getattr(ctx, "bot", None) else update.get_bot()
    await _send_mycases_page(bot, user.id, ctx, flt="all", page=0)


async def cb_mycases_page(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        if query.data == "mycases_noop":
            return
        parts = (query.data or "").split("|")
        flt = parts[1] if len(parts) > 1 else "all"
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        bot = ctx.bot if ctx and getattr(ctx, "bot", None) else query.get_bot()
        edit_q = query if ctx.user_data.get("mycases_view") == "compact" else None
        await _send_mycases_page(bot, query.from_user.id, ctx, flt=flt, page=page, edit_query=edit_q)


async def cb_mycases_view(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Toggle between 5-card view and 1-message Compact List (10 cases/page)."""
    query = update.callback_query
    async with concurrent_ack(query):
        parts = (query.data or "").split("|")
        view = "compact" if (len(parts) > 1 and parts[1] == "compact") else "cards"
        flt = parts[2] if len(parts) > 2 else "all"
        try:
            page = int(parts[3]) if len(parts) > 3 else 0
        except ValueError:
            page = 0
        ctx.user_data["mycases_view"] = view
        bot = ctx.bot if ctx and getattr(ctx, "bot", None) else query.get_bot()
        await _send_mycases_page(bot, query.from_user.id, ctx, flt=flt, page=page)


async def cb_mycases_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Open a single interactive case card selected from Compact List."""
    query = update.callback_query
    async with concurrent_ack(query):
        case_id = (query.data or "").split("|", 1)[1] if "|" in (query.data or "") else ""
        case = await get_case(case_id)
        if not case or case.get("status") != "assigned":
            if getattr(query, "message", None):
                await safe_reply_text(query.message, _inactive_bot_case_text(case), parse_mode=None)
            return
        bot = ctx.bot if ctx and getattr(ctx, "bot", None) else query.get_bot()
        sent = await safe_send_message(
            bot,
            query.from_user.id,
            _active_case_text(case),
            reply_markup=_active_case_keyboard(case["id"], case.get("status", "assigned")),
        )
        if sent:
            ids = ctx.user_data.setdefault("mycases_msg_ids", [])
            ids.append(sent.message_id)
            if len(ids) > 30:
                del ids[:-30]


async def cb_mycases_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        chat_id = query.from_user.id
        msg_ids = list(ctx.user_data.pop("mycases_msg_ids", []) or [])
        if query.message and query.message.message_id not in msg_ids:
            msg_ids.append(query.message.message_id)
        bot = ctx.bot if ctx and getattr(ctx, "bot", None) else query.get_bot()
        await delete_messages_batch(bot, chat_id, msg_ids)


async def cb_mycases_next_case(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Send the single next active case (prioritizing non-reported) without flooding."""
    query = update.callback_query
    async with concurrent_ack(query):
        agent_id = query.from_user.id
        counts, _, _, _, batch = await async_get_agent_cases_page_data(
            agent_id, status_filter="assigned", page=0, per_page=1
        )
        if counts["total"] == 0 or not batch:
            await safe_edit_message_text(query, "✅ No more active cases. You are free!", parse_mode=None, reply_markup=None)
            return

        case = batch[0]
        bot = ctx.bot if ctx and getattr(ctx, "bot", None) else query.get_bot()
        await safe_send_message(
            bot,
            agent_id,
            _active_case_text(case, index=1, total=counts["total"]),
            reply_markup=_active_case_keyboard(case["id"], case.get("status", "assigned")),
        )


async def cmd_mystats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not await asyncio.to_thread(_is_admin, user.id):
        await safe_reply_text(update.message, "Not authorized.", parse_mode=None)
        return

    all_cases = await get_all_cases_for_agent(user.id)
    t_str = today_str()
    w_str = week_start_str()
    today = [c for c in all_cases if chicago_date_str(c.get("assigned_at")) == t_str]
    this_week = [c for c in all_cases if chicago_date_str(c.get("assigned_at")) >= w_str]
    done_all = [c for c in all_cases if c.get("status") == "done"]
    done_week = [c for c in this_week if c.get("status") == "done"]
    active_cnt = sum(1 for c in all_cases if c.get("status") == "assigned")

    text = (
        f"📊 <b>Your Stats</b>\n\n"
        f"Active now: {active_cnt}\n"
        f"Today:      {len(today)} assigned  |  {sum(1 for c in today if c.get('status') == 'done')} closed\n"
        f"This week:  {len(this_week)} assigned  |  {len(done_week)} closed\n"
        f"All time:   {len(all_cases)} total  |  {len(done_all)} closed"
    )
    await safe_reply_text(update.message, text)


async def cmd_casehistory(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not await asyncio.to_thread(_is_admin, user.id):
        await safe_reply_text(update.message, "Not authorized.", parse_mode=None)
        return

    all_cases = await get_all_cases_for_agent(user.id)
    closed_only = [c for c in all_cases if c.get("status") == "done"]

    if not closed_only:
        await safe_reply_text(update.message, "No closed cases yet.", parse_mode=None)
        return

    ctx.user_data["history_msg_ids"] = []
    await _send_history_page(update.message, user.id, page=0, cases=closed_only, ctx=ctx)


async def _send_history_page(target, agent_id: int, page: int, cases=None, ctx=None):
    bot = target.get_bot()
    old_ids = list(ctx.user_data.pop("history_msg_ids", []) or []) if ctx is not None else []
    if ctx is not None:
        ctx.user_data["history_msg_ids"] = []
    del_task = asyncio.create_task(delete_messages_batch(bot, agent_id, old_ids)) if old_ids else None
    try:
        if cases is None:
            all_cases = await get_all_cases_for_agent(agent_id)
            cases = [c for c in all_cases if c.get("status") == "done"]

        total = len(cases)
        if total == 0:
            await safe_send_message(bot, agent_id, "No closed cases yet.", parse_mode=None)
            return

        total_pages = ((total - 1) // CASES_PER_PAGE) + 1
        page = max(0, min(page, total_pages - 1))
        start = page * CASES_PER_PAGE
        end = min(start + CASES_PER_PAGE, total)
        batch = cases[start:end]

        async def _send(text: str, reply_markup=None):
            sent = await safe_send_message(bot, agent_id, text, reply_markup=reply_markup)
            if sent and ctx is not None:
                ids = ctx.user_data.setdefault("history_msg_ids", [])
                ids.append(sent.message_id)
                if len(ids) > 30:
                    del ids[:-30]
            return sent

        for i, case in enumerate(batch):
            num = start + i + 1
            text = (
                f"<b>Case {num}</b>\n\n"
                f"<b>Group:</b> {esc_html(case.get('group_name'))}\n"
                f"<b>Reported by:</b> {esc_html(case.get('driver_name'))}\n"
                f"<b>Issue:</b> {esc_html((case.get('description') or '—')[:120])}\n"
                f"<b>Closed:</b> {esc_html(_fmt_dt(case.get('closed_at')))}"
                + (f"\n<b>Note:</b> {esc_html(case.get('notes'))}" if case.get("notes") else "")
                + (
                    f"\n<b>Replaced part #:</b> {esc_html(case.get('replaced_part_numbers'))}"
                    if case.get("replaced_part_numbers")
                    else ""
                )
            )
            nav = []
            if i == len(batch) - 1:
                if page > 0:
                    nav.append(InlineKeyboardButton("← Prev", callback_data=f"histpage|{page - 1}"))
                if end < total:
                    nav.append(InlineKeyboardButton("Next →", callback_data=f"histpage|{page + 1}"))
            kb = InlineKeyboardMarkup([nav]) if nav else None
            await _send(text, reply_markup=kb)

        footer = f"Page {page + 1} of {total_pages}  ({total} closed)"
        delete_kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🗑 Clear from chat", callback_data="hist_delete_chat"),
        ]])
        await _send(footer, reply_markup=delete_kb)
    finally:
        if del_task is not None:
            await del_task


async def cb_histpage(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        page = int(query.data.split("|")[1])
        agent_id = query.from_user.id
        all_cases = await get_all_cases_for_agent(agent_id)
        closed_only = [c for c in all_cases if c.get("status") == "done"]
        await _send_history_page(query, agent_id, page, cases=closed_only, ctx=ctx)


async def cb_hist_delete_chat(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    async with concurrent_ack(query):
        chat_id = query.from_user.id
        msg_ids = list(ctx.user_data.pop("history_msg_ids", []) or [])
        if query.message and query.message.message_id not in msg_ids:
            msg_ids.append(query.message.message_id)
        await delete_messages_batch(ctx.bot, chat_id, msg_ids)
