"""
Kurtex Alert Bot -- Truck Maintenance Command Center
High-concurrency Telegram bot + SQLite-backed shared API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import warnings
import os
import re
import signal
from datetime import datetime, timezone
from pathlib import Path

from telegram import BotCommandScopeChat, Update
from telegram.error import BadRequest, Conflict, NetworkError, TimedOut
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    PersistenceInput,
    TypeHandler,
    filters,
)
from telegram.request import HTTPXRequest

from api.legacy_runtime import start_api_thread, stop_api_server
from backend.core.config import config
from bot_app.storage import ensure_indexes
from bot_app.storage import get_all_users, get_user, sync_telegram_username
from bot_app.handlers.admin_handler import (
    cb_addrole, cmd_adduser, cmd_editrole, cmd_leaderboard, cmd_listusers, cmd_missed, cmd_removeuser, cmd_report,
    handle_forward,
)
from bot_app.handlers.agent_handler import (
    cb_close_ask,
    cb_close_cancel,
    cb_close_confirm,
    cb_close_parts_cancel,
    cb_close_parts_no,
    cb_close_parts_skip,
    cb_close_parts_yes,
    cb_delete_confirm,
    cb_delete_do,
    cb_delete_keep,
    cb_done_pick,
    cb_hist_delete_chat,
    cb_histpage,
    cb_mycases_clear,
    cb_mycases_next_case,
    cb_mycases_open,
    cb_mycases_page,
    cb_mycases_view,
    cb_solve_cancel,
    cb_solve_confirm,
    cmd_casehistory,
    cmd_done,
    cmd_mycases,
    cmd_mystats,
    recv_close_parts_text,
)
from bot_app.handlers.alert_handler import AlertHandler, TRIGGER_WORDS
from bot_app.handlers.feedback_handler import get_alert_broadcast_conversation
from bot_app.handlers.report_handler import (
    cb_orphan_report_callback,
    get_report_conversation,
    recover_report_text,
)
from bot_app.handlers.scheduler import register_jobs
from bot_app.telegram_utils import safe_answer, safe_reply_text, safe_send_message
from bot_app.update_processor import PerUserUpdateProcessor
from bot_app.persistence import ThreadedPicklePersistence
from bot_app.network import InteractiveTelegramRequest, background_telegram
from bot_app.runtime import ResilientApplication, EventLoopWatchdog
from bot_app.commands import (  # noqa: F401
    BOT_NAME, cleanup_web_code_messages, cmd_help, cmd_shifts, cmd_start, cmd_unassigned, cmd_weblogin,
)


logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

_BOT_STARTED_AT = datetime.now(timezone.utc)
_BOT_RUNTIME = {"updates_processed": 0, "callbacks_processed": 0, "last_update_at": None}

# Known and wanted: these conversations follow a person, not one message.
warnings.filterwarnings("ignore", message=r"If 'per_message=False'")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)


def _heartbeat_path() -> Path:
    return Path(config.DATA_DIR) / "bot_runtime.json"


def _write_bot_heartbeat(username: str = "") -> None:
    path = _heartbeat_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "started_at": _BOT_STARTED_AT.isoformat(),
        "heartbeat_at": datetime.now(timezone.utc).isoformat(),
        "last_update_at": _BOT_RUNTIME.get("last_update_at"),
        "updates_processed": int(_BOT_RUNTIME.get("updates_processed", 0)),
        "callbacks_processed": int(_BOT_RUNTIME.get("callbacks_processed", 0)),
        "polling_running": bool(_BOT_RUNTIME.get("polling_running", False)),
        "username": username or "",
        "railway_service": os.getenv("RAILWAY_SERVICE_NAME", ""),
        "railway_environment": os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT", ""),
        "railway_deployment_id": os.getenv("RAILWAY_DEPLOYMENT_ID", ""),
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        logger.warning("[HEALTH] Could not write bot heartbeat: %s", exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


async def _bot_heartbeat_loop(application: Application) -> None:
    while True:
        try:
            me = application.bot_data.get("bot_identity") or {}
            _BOT_RUNTIME["polling_running"] = bool(application.updater and application.updater.running)
            writer = application.bot_data.get("heartbeat_writer", _write_bot_heartbeat)
            await asyncio.to_thread(writer, me.get("username", ""))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[HEALTH] Bot heartbeat failed")
        await asyncio.sleep(20)


async def runtime_update_middleware(update: Update, ctx) -> None:
    _BOT_RUNTIME["updates_processed"] += 1
    _BOT_RUNTIME["last_update_at"] = datetime.now(timezone.utc).isoformat()
    if update.callback_query is not None:
        _BOT_RUNTIME["callbacks_processed"] += 1


def _acquire_instance_lock():
    from bot_app.instance_lock import acquire
    return acquire(config.DATA_DIR,required=bool(os.getenv("RAILWAY_PROJECT_ID") or os.getenv("RAILWAY_ENVIRONMENT_NAME")))


async def callback_trace_middleware(update: Update, ctx) -> None:
    query = update.callback_query
    if query is None:
        return
    user_id = update.effective_user.id if update.effective_user else None
    logger.info("[CALLBACK] RECEIVED data=%r user=%s", query.data, user_id)


async def auth_middleware(update: Update, ctx) -> None:
    user = update.effective_user
    if not user:
        return
    chat = update.effective_chat

    # Repository reads run off the event loop in either storage mode.
    stored = await asyncio.to_thread(get_user, user.id)
    if stored is not None:
        clean_uname = (user.username or "").strip().lstrip("@")
        if stored.get("username", "") != clean_uname:
            try:
                await asyncio.to_thread(sync_telegram_username, user.id, clean_uname)
            except Exception:
                logger.exception("Unable to refresh Telegram username for user=%s", user.id)

    if chat and chat.type in ("group", "supergroup"):
        msg = update.effective_message
        if msg and msg.text and msg.text.startswith("/"):
            raise ApplicationHandlerStop
        return

    if stored is None:
        if update.callback_query:
            await safe_answer(
                update.callback_query,
                "Your Telegram account is not authorized. Ask an admin to check your numeric Telegram ID.",
                show_alert=True,
            )
        elif update.message:
            await safe_reply_text(
                update.message,
                f"⛔ This Telegram account is not authorized to use Kurtex.\n"
                f"Your Telegram ID: {user.id}\n"
                "If you already have access, switch to your registered Telegram account and send /start again. "
                "Otherwise contact an administrator.",
                parse_mode=None,
            )
        logger.warning("[AUTH] Rejected Telegram interaction user_id=%s chat_type=%s", user.id, getattr(chat, "type", None))
        raise ApplicationHandlerStop


async def close_parts_text_middleware(update: Update, ctx) -> None:
    """Ensure replacement part numbers are never stolen by an older report draft."""
    if ctx.user_data.get("close_parts_case_id"):
        await recv_close_parts_text(update, ctx)
        raise ApplicationHandlerStop


# ── Startup / Shutdown ────────────────────────────────────────────────────────

async def post_init(application: Application) -> None:
    # Updater.start_polling already removes webhooks with bootstrap retries.
    # Optional command-menu registration must not hold up receiving reports.
    await ensure_indexes()
    alert_h = application.bot_data.get("alert_handler")
    if alert_h:
        await asyncio.to_thread(alert_h.load_from_disk)

    base_commands = [
        ("start",       "Register with Kurtex Alert Bot"),
        ("weblogin",    "Get a Kurtex dashboard sign-in code"),
        ("shifts",      "Current shift roster"),
        ("mycases",     "Your active cases"),
        ("unassigned",  "Untouched unassigned cases"),
        ("done",        "Today's closed cases"),
        ("casehistory", "Full closed case history"),
        ("mystats",     "Your performance stats"),
        ("help",        "Commands and help"),
    ]
    manager_commands = base_commands + [
        ("alert",       "Broadcast an alert to all users"),
        ("report",      "Daily summary"),
        ("leaderboard", "Weekly top performers"),
        ("missed",      "Unhandled alerts today"),
        ("listusers",   "List all users and roles"),
        ("adduser",     "Add user by ID"),
        ("removeuser",  "Remove a user"),
        ("editrole",    "Change a user's role"),
    ]

    @background_telegram
    async def register_commands():
        try:
            await application.bot.set_my_commands(base_commands)
            for uid_str, u in (await asyncio.to_thread(get_all_users)).items():
                if u["role"] in ("developer", "super_admin"):
                    try:
                        await application.bot.set_my_commands(
                            manager_commands, scope=BotCommandScopeChat(chat_id=int(uid_str)),
                        )
                    except Exception as exc:
                        logger.warning("Could not set commands for %s: %s", uid_str, exc)
        except Exception:
            logger.exception("Command menu refresh failed; polling remains available")

    application.bot_data["commands_task"] = asyncio.create_task(register_commands(), name="kurtex-commands")
    me = application.bot.bot  # Cached by Application.initialize; no extra getMe request.
    application.bot_data["bot_identity"] = {"id": me.id, "username": me.username or ""}
    writer = application.bot_data.get("heartbeat_writer", _write_bot_heartbeat)
    await asyncio.to_thread(writer, me.username or "")
    application.bot_data["heartbeat_task"] = asyncio.create_task(
        _bot_heartbeat_loop(application), name="kurtex-bot-heartbeat"
    )
    application.bot_data["watchdog_task"] = asyncio.create_task(
        EventLoopWatchdog().run(), name="kurtex-loop-watchdog"
    )
    logger.info("%s started as @%s", BOT_NAME, me.username)


async def post_stop(application: Application) -> None:
    tasks = [application.bot_data.pop(key, None) for key in ("heartbeat_task", "commands_task", "watchdog_task")]
    tasks = [task for task in tasks if task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    alert_h = application.bot_data.get("alert_handler")
    if alert_h:
        await alert_h.stop_background()


async def post_shutdown(application: Application) -> None:
    await post_stop(application)
    stop_api_server()


# ── Commands ──────────────────────────────────────────────────────────────────


def _register_sigterm(application: Application):
    def _handle(signum, frame):
        logger.info("SIGTERM -- shutting down API worker and notifying admins")
        stop_api_server()

        async def _notify():
            try:
                for uid, udata in application.user_data.items():
                    if udata.get("report_case_id"):
                        try:
                            await safe_send_message(
                                application.bot,
                                uid,
                                "⚠️ <b>Bot is restarting.</b>\n\n"
                                "Your in-progress report is saved periodically. "
                                "When the bot returns, try continuing the report. "
                                "If the session has expired, open /mycases and press Report again.",
                            )
                        except Exception:
                            pass
            except Exception as exc:
                logger.warning("SIGTERM notify error: %s", exc)

        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(_notify())
        except Exception:
            pass

    signal.signal(signal.SIGTERM, _handle)


def build_application(report_persistence, *, bot_request=None, updates_request=None,
                      on_init=post_init, on_stop=post_stop, on_shutdown=post_shutdown):
    alert_h = AlertHandler()
    if bot_request is None:
        bot_request = InteractiveTelegramRequest(
            connection_pool_size=64, connect_timeout=5.0, read_timeout=10.0,
            write_timeout=30.0, pool_timeout=3.0,
        )
    if updates_request is None:
        updates_request = HTTPXRequest(
            connection_pool_size=4, connect_timeout=5.0, read_timeout=10.0,
            write_timeout=10.0, pool_timeout=3.0,
        )

    app = (
        Application.builder()
        .application_class(ResilientApplication)
        .token(config.TELEGRAM_TOKEN)
        .request(bot_request)
        .get_updates_request(updates_request)
        .persistence(report_persistence)
        .concurrent_updates(PerUserUpdateProcessor(max_active=16))
        .post_init(on_init)
        .post_stop(on_stop)
        .post_shutdown(on_shutdown)
        .build()
    )

    import bot_app.handlers.agent_handler as _ah
    _ah._bot_ref = app.bot

    async def error_handler(update, ctx):
        update_id = getattr(update, "update_id", "unknown") if update else "unknown"
        error = ctx.error

        if isinstance(error, Conflict) and "webhook" in str(error).lower():
            logger.error("[TELEGRAM] Polling/webhook conflict (update_id=%s): %s", update_id, error)
            try:
                await ctx.bot.delete_webhook(drop_pending_updates=False)
            except Exception as cleanup_error:
                logger.exception("[TELEGRAM] Failed to recover from webhook conflict: %s", cleanup_error)
            return

        if isinstance(error, BadRequest):
            logger.error(
                "Telegram rejected an update response (update_id=%s): %s",
                update_id, error,
                exc_info=(type(error), error, error.__traceback__),
            )
            return

        if isinstance(error, (NetworkError, TimedOut)):
            logger.warning("Telegram network interruption (update_id=%s): %s; polling will retry", update_id, error)
            return

        logger.error(
            "Unhandled update error (update_id=%s): %s",
            update_id, error,
            exc_info=(type(error), error, error.__traceback__),
        )

    app.add_error_handler(error_handler)
    app.bot_data["alert_handler"] = alert_h
    _register_sigterm(app)

    private = filters.ChatType.PRIVATE

    app.add_handler(TypeHandler(Update, runtime_update_middleware), group=-4)
    app.add_handler(TypeHandler(Update, callback_trace_middleware), group=-3)
    app.add_handler(TypeHandler(Update, auth_middleware), group=-2)
    app.add_handler(
        MessageHandler(private & filters.TEXT & ~filters.COMMAND, close_parts_text_middleware),
        group=-1,
    )

    # ── Core commands ──
    app.add_handler(CommandHandler("start",       cmd_start,       filters=private))
    app.add_handler(CommandHandler("weblogin", cmd_weblogin, filters=private))
    app.add_handler(CommandHandler("shifts",      cmd_shifts,      filters=private))
    app.add_handler(CommandHandler("help",        cmd_help,        filters=private))
    app.add_handler(CommandHandler("done",        cmd_done,        filters=private))
    app.add_handler(CommandHandler("mycases",     cmd_mycases,     filters=private))
    app.add_handler(CommandHandler("unassigned",  cmd_unassigned,  filters=private))
    app.add_handler(CommandHandler("casehistory", cmd_casehistory, filters=private))
    app.add_handler(CommandHandler("mystats",     cmd_mystats,     filters=private))

    # ── Admin report commands ──
    app.add_handler(CommandHandler("report",      cmd_report,      filters=private))
    app.add_handler(CommandHandler("leaderboard", cmd_leaderboard, filters=private))
    app.add_handler(CommandHandler("missed",      cmd_missed,      filters=private))

    # ── User management commands ──
    app.add_handler(CommandHandler("adduser",    cmd_adduser,    filters=private))
    app.add_handler(CommandHandler("removeuser", cmd_removeuser, filters=private))
    app.add_handler(CommandHandler("editrole",   cmd_editrole,   filters=private))
    app.add_handler(CommandHandler("listusers",  cmd_listusers,  filters=private))

    # ── Forward-to-add ──
    app.add_handler(MessageHandler(private & filters.FORWARDED, handle_forward))
    app.add_handler(CallbackQueryHandler(cb_addrole, pattern=r"^addrole\|"))

    # Driver reporting and team alerts stay in Telegram; app feedback is dashboard-only.
    app.add_handler(get_alert_broadcast_conversation())
    app.add_handler(get_report_conversation())

    async def recover_private_text(update, ctx):
        if ctx.user_data.get("close_parts_case_id"):
            await recv_close_parts_text(update, ctx)
        else:
            await recover_report_text(update, ctx)

    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, recover_private_text))
    app.add_handler(CallbackQueryHandler(cb_orphan_report_callback, pattern=r"^rpt_"))

    def _build_pattern(words):
        return "|".join(
            re.escape(w) if w.startswith("#") else r"\b" + re.escape(w) + r"\b"
            for w in words
        )

    _trigger_regex = f"(?i)({_build_pattern(TRIGGER_WORDS)})"
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & (filters.TEXT | filters.PHOTO)
        & (filters.Regex(_trigger_regex) | filters.CaptionRegex(_trigger_regex)),
        alert_h.handle,
    ))

    # ── Callbacks ──
    app.add_handler(CallbackQueryHandler(alert_h.handle_assignment,  pattern=r"^(assign|assignrpt|ignore)\|"))
    app.add_handler(CallbackQueryHandler(alert_h.handle_reassign,    pattern=r"^reassign_"))
    app.add_handler(CallbackQueryHandler(cb_mycases_page,            pattern=r"^(mycases_page\||mycases_noop$)"))
    app.add_handler(CallbackQueryHandler(cb_mycases_view,            pattern=r"^mycases_view\|"))
    app.add_handler(CallbackQueryHandler(cb_mycases_open,            pattern=r"^mycases_open\|"))
    app.add_handler(CallbackQueryHandler(cb_mycases_clear,           pattern=r"^mycases_clear$"))
    app.add_handler(CallbackQueryHandler(cb_mycases_next_case,       pattern=r"^mycases_next_case$"))
    app.add_handler(CallbackQueryHandler(cb_done_pick,               pattern=r"^done_pick\|"))
    app.add_handler(CallbackQueryHandler(cb_close_ask,               pattern=r"^close_ask\|"))
    app.add_handler(CallbackQueryHandler(cb_solve_confirm,           pattern=r"^solve_confirm\|"))
    app.add_handler(CallbackQueryHandler(cb_solve_cancel,            pattern=r"^solve_cancel\|"))
    app.add_handler(CallbackQueryHandler(cb_close_confirm,           pattern=r"^close_confirm\|"))
    app.add_handler(CallbackQueryHandler(cb_close_parts_yes,         pattern=r"^close_parts_yes\|"))
    app.add_handler(CallbackQueryHandler(cb_close_parts_no,          pattern=r"^close_parts_no\|"))
    app.add_handler(CallbackQueryHandler(cb_close_parts_skip,        pattern=r"^close_parts_skip\|"))
    app.add_handler(CallbackQueryHandler(cb_close_parts_cancel,      pattern=r"^close_parts_cancel\|"))
    app.add_handler(CallbackQueryHandler(cb_close_cancel,            pattern=r"^close_cancel\|"))
    app.add_handler(CallbackQueryHandler(cb_delete_confirm,          pattern=r"^delete_confirm\|"))
    app.add_handler(CallbackQueryHandler(cb_delete_do,               pattern=r"^delete_do\|"))
    app.add_handler(CallbackQueryHandler(cb_delete_keep,             pattern=r"^delete_keep\|"))
    app.add_handler(CallbackQueryHandler(cb_histpage,                pattern=r"^histpage\|"))
    app.add_handler(CallbackQueryHandler(cb_hist_delete_chat,        pattern=r"^hist_delete_chat$"))

    register_jobs(app)
    if app.job_queue is not None:
        app.job_queue.run_repeating(cleanup_web_code_messages, interval=15, first=5, name='web_code_cleanup')

    return app


def main():
    from backend.infrastructure.maintenance import require_writers_enabled
    require_writers_enabled()
    if os.environ.get("KURTEX_RUNTIME") == "telegram-postgres":
        raise RuntimeError("Start the independent PostgreSQL Telegram runtime explicitly")
    instance_lock = _acquire_instance_lock()
    if instance_lock is None:
        raise SystemExit(1)
    report_persistence = ThreadedPicklePersistence(
        filepath=Path(config.DATA_DIR) / "telegram_report_sessions.pickle",
        store_data=PersistenceInput(
            user_data=True, chat_data=False, bot_data=False, callback_data=False,
        ),
        update_interval=30,
    )
    app = build_application(report_persistence)
    start_api_thread()
    logger.info("Starting %s...", BOT_NAME)
    app.run_polling(
        drop_pending_updates=False,
        timeout=10,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()
