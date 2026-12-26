"""handlers/alert_handler.py -- Fast, durable alert routing and assignment."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from copy import deepcopy
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from backend.core.app_time import parse_timestamp, utc_now
from bot_app.storage import get_all_admins, get_on_shift_admins
from bot_app.storage import (
    async_assign_case,
    async_create_alert_case,
    async_mark_missed,
    async_save_unassigned_alert_delivery,
    async_delete_active_alert,
    async_get_case,
    async_set_report_msg_id,
    async_upsert_active_alert,
    load_active_alerts,
)
from bot_app.storage import get_all_user_dicts, is_authorized
from bot_app.handlers.alert_delivery import (
    NUDGE_COOLDOWN_SECONDS, PARTIAL_ESCALATION_MAX_ATTEMPTS,
    delivery_due, finish_attempt, issue_key, new_delivery,
    same_recent_issue, source_alert_id,
)
from bot_app.network import background_telegram
from bot_app.telegram_utils import (
    concurrent_ack,
    esc_html,
    safe_answer,
    safe_delete_message,
    safe_edit_message_text,
    safe_send_message,
)

logger = logging.getLogger(__name__)
TRIGGER_WORDS = ["#maintenance", "#repairs", "#repair"]

ESCALATION_FIRST_MINUTES = 10
ESCALATION_REPEAT_MINUTES = 10
ESCALATION_MAX_ROUNDS = 5

_HTML_MODE = getattr(ParseMode, "HTML", "HTML")


class AlertHandler:
    def __init__(self):
        self._alerts: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._delivery_in_flight: set[str] = set()
        self._delivery_slots = asyncio.Semaphore(4)
        self._short_map: dict[str, str] = {}
        self._state_lock = threading.RLock()
        self._reload_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task] = set()

    # ── Persistence ───────────────────────────────────────────────────────────

    def load_from_disk(self):
        """Reload open/active alerts in one SQLite query (excludes closed cases)."""
        raw = load_active_alerts()
        with self._state_lock:
            # A callback-triggered reload must not replace an in-flight delivery
            # snapshot with older persisted state.
            raw.update({
                aid: record for aid, record in self._alerts.items()
                if aid in self._delivery_in_flight
            })
            self._alerts.clear()
            self._short_map.clear()
            for aid, record in raw.items():
                self._alerts[aid] = record
                self._short_map[aid.replace("-", "")[:12]] = aid
        logger.info("Loaded %d active alerts from database", len(raw))

    def _evict_memory(self, alert_id: str) -> None:
        with self._state_lock:
            self._alerts.pop(alert_id, None)
            self._locks.pop(alert_id, None)
            self._short_map.pop(alert_id.replace("-", "")[:12], None)

    def _spawn_bg(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task):
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc:
                logger.error(
                    "Background alert task failed: %s",
                    exc,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )

        task.add_done_callback(_done)
        return task

    # ── Helpers ───────────────────────────────────────────────────────────────

    async def stop_background(self):
        tasks = list(self._bg_tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _make_kb(self, alert_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Assign", callback_data=f"assign|{alert_id}"),
            InlineKeyboardButton("🚫 Ignore", callback_data=f"ignore|{alert_id}"),
        ]])

    def _register_alert(self, alert_id: str) -> str:
        short_id = alert_id.replace("-", "")[:12]
        with self._state_lock:
            self._short_map[short_id] = alert_id
        return alert_id

    def _resolve(self, token: str):
        with self._state_lock:
            if token in self._alerts:
                return token, self._alerts[token]
            alert_id = self._short_map.get(token, token)
            return alert_id, self._alerts.get(alert_id)

    async def _restore_from_case(self, case_id: str):
        """Rebuild callback state when alert was evicted or restarted."""
        case = await async_get_case(case_id)
        if not case or case.get("status") == "done":
            return case_id, None
        record = {
            "alert_id": case_id,
            "recipients": {},
            "taken_by": (
                [case.get("agent_id"), case.get("agent_name")]
                if case.get("agent_id") is not None
                else None
            ),
            "created_at": case.get("opened_at") or utc_now().isoformat(),
            "last_escalated_at": None,
            "escalation_count": 0,
            "driver_id": 0,
            "driver_name": case.get("driver_name") or "Unknown",
            "driver_username": case.get("driver_username"),
            "group_name": case.get("group_name") or "Driver Group",
            "text": case.get("description") or "",
        }
        with self._state_lock:
            self._alerts[case_id] = record
            self._short_map[case_id.replace("-", "")[:12]] = case_id
        if record["taken_by"] is None:
            await async_upsert_active_alert(case_id, record)
        logger.info("Restored alert state for case %s", case_id)
        return case_id, record

    def _get_lock(self, alert_id: str) -> asyncio.Lock:
        with self._state_lock:
            if alert_id not in self._locks:
                self._locks[alert_id] = asyncio.Lock()
            return self._locks[alert_id]

    # ── Group trigger handler ─────────────────────────────────────────────────

    @background_telegram
    async def handle(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        chat = update.effective_chat
        if not msg or not chat:
            return
        text = msg.text or msg.caption or ""
        if not any(word.casefold() in text.casefold() for word in TRIGGER_WORDS):
            return

        is_anonymous = msg.sender_chat is not None
        if not is_anonymous and (not update.effective_user or update.effective_user.is_bot):
            logger.info("Alert suppressed chat=%s message=%s reason=bot_or_missing_sender", chat.id, msg.message_id)
            return

        photo = msg.photo[-1] if msg.photo else None
        driver_id = msg.sender_chat.id if is_anonymous else update.effective_user.id
        now = utc_now()
        alert_id = source_alert_id(chat.id, msg.message_id)
        logger.info("Alert detected id=%s chat=%s message=%s sender=%s", alert_id, chat.id, msg.message_id, driver_id)

        key = issue_key(
            chat.id, getattr(msg, "message_thread_id", None), text,
            getattr(getattr(msg, "reply_to_message", None), "message_id", None),
            getattr(photo, "file_unique_id", None),
        )
        with self._state_lock:
            if alert_id in self._alerts:
                logger.info("Alert suppressed id=%s reason=duplicate_telegram_message", alert_id)
                return
            candidates = list(self._alerts.items()) if key is not None else []

        # A distinct tag in another truck's group (or a bare new tag in the
        # same group) is never suppressed merely because the sender is the same.
        for existing_id, existing in reversed(candidates):
            if not same_recent_issue(existing, key, now, parse_timestamp):
                continue
            case = await async_get_case(existing_id)
            if not case or case.get("agent_id") is not None or case.get("status") not in ("open", "missed"):
                continue
            logger.info("Alert coalesced id=%s existing=%s chat=%s reason=same_recent_issue", alert_id, existing_id, chat.id)
            await self._queue_nudge(existing_id, existing, ctx)
            return

        chat_title = chat.title or "Driver Group"
        if is_anonymous:
            driver_name = msg.sender_chat.title or chat_title
            driver_username = None
        else:
            user = update.effective_user
            driver_name = f"{user.first_name} {user.last_name or ''}".strip()
            driver_username = user.username or None

        record = {
            "alert_id": alert_id,
            "recipients": {},
            "taken_by": None,
            "created_at": now.isoformat(),
            "last_escalated_at": None,
            "escalation_count": 0,
            "driver_id": driver_id,
            "driver_name": driver_name,
            "driver_username": driver_username,
            "group_name": chat_title,
            "text": text,
            "source_chat_id": chat.id,
            "source_message_id": msg.message_id,
            "issue_key": key,
            "initial_delivery": new_delivery(now, photo_id=photo.file_id if photo else None),
        }
        try:
            created = await async_create_alert_case(
                alert_id, driver_name, driver_username, chat_title, text, deepcopy(record)
            )
        except Exception:
            logger.exception("Alert failed id=%s stage=persist_case", alert_id)
            raise
        if not created:
            logger.info("Alert suppressed id=%s reason=duplicate_persisted_telegram_message", alert_id)
            return

        with self._state_lock:
            self._alerts[alert_id] = record
            self._short_map[alert_id.replace("-", "")[:12]] = alert_id

        logger.info("Alert queued id=%s kind=initial", alert_id)
        # Do not block more driver updates on Telegram transport.
        self._spawn_bg(self.process_alert(ctx, alert_id, record, schedule=False))

    async def _save_delivery(self, alert_id, record):
        if record.get("taken_by") is not None:
            return False
        saved = await async_save_unassigned_alert_delivery(alert_id, deepcopy(record))
        if not saved:
            logger.info("Alert delivery stopped id=%s reason=case_not_unassigned", alert_id)
            if record.get("taken_by") is None:
                self._evict_memory(alert_id)
        return saved

    async def _queue_nudge(self, alert_id, record, ctx):
        now = utc_now()
        last = parse_timestamp(record.get("last_nudge_at"))
        if record.get("nudge_delivery") or (last and (now - last).total_seconds() < NUDGE_COOLDOWN_SECONDS):
            logger.info("Alert nudge suppressed id=%s reason=group_issue_nudge_cooldown", alert_id)
            return
        record["last_nudge_at"] = now.isoformat()
        record["nudge_delivery"] = new_delivery(now)
        if await self._save_delivery(alert_id, record):
            logger.info("Alert queued id=%s kind=nudge", alert_id)
            self._spawn_bg(self.process_alert(ctx, alert_id, record, schedule=False))

    async def _delivery_recipients(self, kind, batch):
        if kind == "escalation":
            if batch.get("round", 1) >= ESCALATION_MAX_ROUNDS:
                admins = await asyncio.to_thread(
                    lambda: [u for u in get_all_user_dicts() if u.get("role") == "super_admin"]
                )
            else:
                admins = await asyncio.to_thread(get_all_admins)
        else:
            admins = await asyncio.to_thread(lambda: get_on_shift_admins() or get_all_admins())
        return sorted({int(a["id"]) for a in admins})

    def _delivery_text(self, kind, record, batch):
        group = esc_html(record.get("group_name", "Driver Group"))
        driver = esc_html(record.get("driver_name", "—"))
        issue = esc_html((record.get("text") or "")[:200])
        if kind == "initial":
            return (
                f"🔔 You have been mentioned in <b>{group}</b>\n\n"
                f"👤 <b>Reported by:</b> {driver}\n📝 <b>Issue:</b> {issue}"
            )
        if kind == "nudge":
            return (
                f"⚠️ <b>Case still unassigned!</b>\n\n"
                f"👤 <b>Driver:</b> {driver} keeps reporting this issue.\n"
                f"📌 <b>Group:</b> {group}\n📝 <b>Issue:</b> {issue}\n\nPlease assign it."
            )
        created = parse_timestamp(record.get("created_at"))
        age = int((utc_now() - created).total_seconds() // 60) if created else 0
        return (
            f"🔔 <b>Unassigned Alert — {age}m old</b> "
            f"(reminder {batch['round']}/{ESCALATION_MAX_ROUNDS})\n\n"
            f"📌 <b>Group:</b> {group}\n👤 <b>Driver:</b> {driver}\n📝 {issue}\n\n"
            "⚠️ <b>Please respond!</b>"
        )

    async def _deliver_batch(self, ctx, alert_id, record, kind, batch):
        """Persist recipient targets before sending and retry only failures."""
        if batch.get("pending") is None:
            targets = await self._delivery_recipients(kind, batch)
            if targets:
                batch["pending"] = targets
        if not await self._save_delivery(alert_id, record):
            return
        pending = batch.get("pending") or []
        if not pending:
            finish_attempt(batch, [], utc_now())
            await self._save_delivery(alert_id, record)
            logger.warning("Alert failed id=%s kind=%s reason=no_recipients retry_at=%s", alert_id, kind, batch["next_at"])
            return

        text = self._delivery_text(kind, record, batch)
        kb = self._make_kb(self._register_alert(alert_id))

        async def send_one(recipient):
            try:
                photo_id = batch.get("photo_id") if kind == "initial" else None
                if photo_id:
                    try:
                        msg = await ctx.bot.send_photo(
                            recipient, photo=photo_id, caption=text, parse_mode=_HTML_MODE, reply_markup=kb
                        )
                    except BadRequest:
                        logger.warning("Alert photo rejected id=%s recipient=%s; trying text", alert_id, recipient)
                        msg = await safe_send_message(ctx.bot, recipient, text, reply_markup=kb)
                else:
                    msg = await safe_send_message(ctx.bot, recipient, text, reply_markup=kb)
                if not msg:
                    raise RuntimeError("Telegram returned no message")
                logger.info("Alert delivered id=%s kind=%s recipient=%s message=%s", alert_id, kind, recipient, msg.message_id)
                return recipient, msg.message_id
            except Exception as exc:
                logger.warning("Alert failed id=%s kind=%s recipient=%s error=%s", alert_id, kind, recipient, type(exc).__name__)
                return None

        results = await asyncio.gather(*(send_one(recipient) for recipient in pending))
        successes = [result for result in results if result is not None]
        if kind == "initial" and not successes and not batch.get("delivered") and not batch.get("widened"):
            # Nobody on duty could be reached: tell the rest of the team now instead of waiting for the escalation.
            everyone = await asyncio.to_thread(get_all_admins)
            others = sorted({int(a["id"]) for a in everyone} - set(pending))
            batch["widened"] = True
            if others:
                batch["pending"] = pending + others
                results = await asyncio.gather(*(send_one(recipient) for recipient in others))
                successes = [result for result in results if result is not None]

        async with self._get_lock(alert_id):
            for recipient, message_id in successes:
                # JSON-loaded keys are strings; avoid duplicated recipient entries.
                recipients = record.setdefault("recipients", {})
                key = str(recipient)
                ids = recipients.setdefault(key, [])
                for previous in recipients.pop(recipient, []):
                    if previous not in ids:
                        ids.append(previous)
                if message_id not in ids:
                    ids.append(message_id)
            first_success = not batch.get("delivered") and bool(successes)
            complete = finish_attempt(batch, [recipient for recipient, _ in successes], utc_now())
            if not batch.get("delivered") and batch["attempts"] % 3 == 0:
                # Refresh routing after repeated total failure (e.g. a shift
                # change or corrected recipient list).
                batch["pending"] = None
            if kind == "escalation" and first_success:
                record["escalation_count"] = batch["round"]
                record["last_escalated_at"] = utc_now().isoformat()
                logger.info("Alert %s escalation #%d delivered", alert_id, batch["round"])

            # An escalation must not stall forever on one unreachable agent
            # after somebody got it. The next escalation includes all eligible
            # recipients again; initial alerts keep retrying until handled.
            partial_expired = (
                kind == "escalation" and batch.get("delivered")
                and batch["attempts"] >= PARTIAL_ESCALATION_MAX_ATTEMPTS
            )
            if complete or partial_expired:
                record.pop(f"{kind}_delivery", None)
            if not complete:
                logger.warning(
                    "Alert %s id=%s kind=%s remaining=%d attempts=%d next_at=%s",
                    "partial_delivery" if partial_expired else "retry_scheduled",
                    alert_id, kind, len(batch.get("pending") or []), batch["attempts"], batch["next_at"],
                )

            saved = await self._save_delivery(alert_id, record)

        # Assignment may have won the race while transport was awaiting a
        # response. Remove late DMs instead of resurrecting a claimed case.
        if not saved and successes:
            await asyncio.gather(
                *(safe_delete_message(ctx.bot, recipient, mid) for recipient, mid in successes),
                return_exceptions=True,
            )

    @background_telegram
    async def process_alert(self, ctx, alert_id, record, *, schedule):
        with self._state_lock:
            if alert_id in self._delivery_in_flight or record.get("taken_by") is not None:
                return
            self._delivery_in_flight.add(alert_id)
        try:
            async with self._delivery_slots:
                now = utc_now()
                if schedule:
                    created = parse_timestamp(record.get("created_at"))
                    if created and now - created >= timedelta(minutes=ESCALATION_FIRST_MINUTES):
                        if not record.get("missed_checked"):
                            await async_mark_missed(alert_id)
                            record["missed_checked"] = True
                        last = parse_timestamp(record.get("last_escalated_at"))
                        count = int(record.get("escalation_count", 0))
                        if (
                            not record.get("escalation_delivery")
                            and count < ESCALATION_MAX_ROUNDS
                            and (last is None or now - last >= timedelta(minutes=ESCALATION_REPEAT_MINUTES))
                        ):
                            record["escalation_delivery"] = new_delivery(now, round=count + 1)
                            if not await self._save_delivery(alert_id, record):
                                return
                            logger.info("Alert queued id=%s kind=escalation round=%s", alert_id, count + 1)
                for kind in ("initial", "nudge", "escalation"):
                    if record.get("taken_by") is not None:
                        return
                    batch = record.get(f"{kind}_delivery")
                    if delivery_due(batch, utc_now(), parse_timestamp):
                        await self._deliver_batch(ctx, alert_id, record, kind, batch)
        finally:
            with self._state_lock:
                self._delivery_in_flight.discard(alert_id)

    # ── Assignment ────────────────────────────────────────────────────────────

    async def _replace_alert_message(self, query, text: str):
        try:
            if query.message and query.message.caption is not None:
                await query.edit_message_caption(caption=text, reply_markup=None)
            else:
                await safe_edit_message_text(query, text, parse_mode=None, reply_markup=None)
        except TelegramError as exc:
            logger.warning("Could not update alert message: %s", exc)

    async def _cleanup_assignment_messages(self, record: dict, admin_id: int, name: str, ctx):
        done_text = f"✅ Case assigned to {name}.\nNo action needed."
        sem = asyncio.Semaphore(8)

        async def clean_one(chat_id, message_id):
            async with sem:
                try:
                    cid = int(chat_id)
                    if cid == admin_id:
                        await safe_delete_message(ctx.bot, cid, message_id)
                        return
                    try:
                        await ctx.bot.edit_message_text(
                            chat_id=cid,
                            message_id=message_id,
                            text=done_text,
                            reply_markup=None,
                        )
                    except TelegramError as exc:
                        err = str(exc).lower()
                        if "there is no text" in err or "caption" in err:
                            await ctx.bot.edit_message_caption(
                                chat_id=cid,
                                message_id=message_id,
                                caption=done_text,
                                reply_markup=None,
                            )
                except (TelegramError, ValueError, TypeError):
                    pass

        tasks = [
            clean_one(chat_id, message_id)
            for chat_id, message_ids in record.get("recipients", {}).items()
            for message_id in message_ids
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @background_telegram
    async def _post_assignment_updates(self, record, admin, name, alert_id, prev_agent_id, ctx):
        try:
            await self._cleanup_assignment_messages(record, admin.id, name, ctx)

            if prev_agent_id and prev_agent_id != admin.id:
                await safe_send_message(
                    ctx.bot,
                    prev_agent_id,
                    f"🔁 <b>Case taken over by {esc_html(name)}</b>\n\n"
                    "The case you reassigned has been accepted.\n"
                    "It has been removed from your active cases.",
                )

            from backend.core.config import config as cfg
            dest_id = cfg.REPORTS_GROUP_ID
            if dest_id:
                created_at = parse_timestamp(record.get("created_at"))
                secs = int((utc_now() - created_at).total_seconds()) if created_at else 0
                action = "Reassigned" if prev_agent_id else "Assigned"
                report_text = (
                    f"✅ <b>Case {action}</b>\n\n"
                    f"📌 <b>Group:</b> {esc_html(record.get('group_name', '—'))}\n"
                    f"👤 <b>Reported by:</b> {esc_html(record.get('driver_name', '—'))}\n"
                    f"🙋 <b>Handled by:</b> {esc_html(name)}\n"
                    f"⏱ <b>Response:</b> {secs}s\n"
                    f"📝 {esc_html((record.get('text') or '(no details)')[:200])}"
                )
                try:
                    sent = await safe_send_message(ctx.bot, dest_id, report_text)
                    if sent:
                        await async_set_report_msg_id(alert_id, sent.message_id)
                except TelegramError as exc:
                    logger.warning("Could not post assignment to reports for %s: %s", alert_id, exc)
        finally:
            # Once claimed & old DMs cleaned, evict from active_alerts table & memory.
            with self._state_lock:
                current = self._alerts.get(alert_id)
                still_assigned = current is None or (
                    current.get("taken_by") is not None and not current.get("reassign_requested")
                )
            if still_assigned:
                await async_delete_active_alert(alert_id)
                self._evict_memory(alert_id)

    async def _do_assign(self, admin, name, alert_id, record, ctx):
        lock = self._get_lock(alert_id)
        async with lock:
            previous = record.get("taken_by")
            prev_agent_id = previous[0] if previous else None
            allow_reassign = bool(record.get("reassign_requested"))
            claimed = await async_assign_case(
                case_id=alert_id,
                agent_id=admin.id,
                agent_name=name,
                agent_username=admin.username,
                allow_reassign=allow_reassign,
            )
            if not claimed:
                return False
            record["taken_by"] = [admin.id, name]
            record.pop("reassign_requested", None)
            snapshot = {
                **record,
                "recipients": {k: list(v) for k, v in (record.get("recipients") or {}).items()},
            }
            await async_upsert_active_alert(alert_id, snapshot)

        self._spawn_bg(
            self._post_assignment_updates(snapshot, admin, name, alert_id, prev_agent_id, ctx)
        )
        return True

    async def handle_assignment(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        admin = update.effective_user
        if query is None or admin is None:
            return

        if not await asyncio.to_thread(is_authorized, admin.id):
            await safe_answer(query, "Not authorized.", show_alert=True)
            return

        async with concurrent_ack(query, "Processing..."):
            name = f"{admin.first_name} {admin.last_name or ''}".strip()
            parts = (query.data or "").split("|")
            action = parts[0]
            short_id = parts[1] if len(parts) > 1 else ""

            alert_id, record = self._resolve(short_id)

            if not record:
                async with self._reload_lock:
                    alert_id, record = self._resolve(short_id)
                    if not record:
                        await asyncio.to_thread(self.load_from_disk)
                        alert_id, record = self._resolve(short_id)

            if not record:
                alert_id, record = await self._restore_from_case(alert_id)

            if not record:
                await self._replace_alert_message(query, "✅ This alert was already handled.")
                return

            if action == "ignore":
                await self._replace_alert_message(
                    query, "🚫 You ignored this alert. Another agent can still take it."
                )
                return

            if action in ("assign", "assignrpt"):
                if record.get("taken_by") is not None and not record.get("reassign_requested"):
                    if record["taken_by"][0] == admin.id:
                        text = "✅ You already have this case. Use /mycases to manage it."
                    else:
                        text = "✅ Already assigned to someone else."
                    await self._replace_alert_message(query, text)
                    return

                saved = dict(record)
                success = await self._do_assign(admin, name, alert_id, record, ctx)
                if not success:
                    await self._replace_alert_message(query, "✅ Already assigned to someone else.")
                    return

                case_text = (
                    f"📋 <b>Active Case</b>\n\n"
                    f"📌 <b>Group:</b> {esc_html(saved.get('group_name', '—'))}\n"
                    f"👤 <b>Reported by:</b> {esc_html(saved.get('driver_name', '—'))}\n"
                    f"📝 <b>Issue:</b> {esc_html((saved.get('text') or '—')[:200])}"
                )
                case_kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Solve",    callback_data=f"close_ask|{alert_id}"),
                    InlineKeyboardButton("📋 Report",   callback_data=f"solve|{alert_id}"),
                    InlineKeyboardButton("🔁 Reassign", callback_data=f"reassign_{alert_id}"),
                ]])
                try:
                    await safe_send_message(ctx.bot, admin.id, case_text, reply_markup=case_kb)
                except TelegramError as exc:
                    logger.error("Case %s was assigned but active-case DM failed: %s", alert_id, exc)

    async def handle_reassign(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        admin = update.effective_user
        async with concurrent_ack(query):
            name = f"{admin.first_name} {admin.last_name or ''}".strip()

            alert_id = query.data.replace("reassign_", "", 1)
            with self._state_lock:
                record = self._alerts.get(alert_id)
            if record is None:
                _, record = await self._restore_from_case(alert_id)

            if record is None:
                await self._replace_alert_message(query, "This case is no longer active.")
                return

            record["reassign_requested"] = True
            await async_upsert_active_alert(alert_id, record)

            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except TelegramError:
                pass
            await safe_send_message(
                ctx.bot,
                admin.id,
                f"🔁 <b>{esc_html(name)}</b> marked this for reassignment. Notifying other agents...",
            )

            original = (query.message.caption or query.message.text or "") if query.message else ""
            dm_text = (
                f"🔁 <b>Reassign Request</b> — {esc_html(name)} needs someone to take over:\n\n"
                f"{esc_html(original[:300])}"
            )

            kb = self._make_kb(self._register_alert(alert_id))

            async def notify_agent(a):
                try:
                    sent = await safe_send_message(ctx.bot, a["id"], dm_text, reply_markup=kb)
                    if sent:
                        record["recipients"].setdefault(a["id"], []).append(sent.message_id)
                except TelegramError as exc:
                    logger.warning("Could not send reassignment %s to %s: %s", alert_id, a["id"], exc)

            all_admins = await asyncio.to_thread(get_all_admins)
            recipients = [a for a in all_admins if a["id"] != admin.id]
            if recipients:
                await asyncio.gather(*(notify_agent(a) for a in recipients), return_exceptions=True)
            await async_upsert_active_alert(alert_id, record)
            logger.info("Reassignment requested for %s by %s", alert_id, admin.id)
