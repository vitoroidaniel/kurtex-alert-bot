"""DST-safe daily report and bounded, durable alert-delivery checks."""

from __future__ import annotations

import asyncio
import logging
from datetime import time

from telegram.ext import Application

from backend.core.app_time import MOLDOVA_TZ, MOLDOVA_TIMEZONE_LABEL
from backend.core.config import config
from bot_app.handlers.admin_handler import send_daily_report
from bot_app.handlers.alert_handler import (
    ESCALATION_FIRST_MINUTES, ESCALATION_REPEAT_MINUTES, ESCALATION_MAX_ROUNDS,
)
from bot_app.network import background_telegram

logger = logging.getLogger(__name__)


@background_telegram
async def job_daily_report(ctx) -> None:
    dest = config.REPORTS_GROUP_ID
    if not dest:
        logger.warning("No REPORTS_GROUP_ID -- skipping daily report.")
        return
    await send_daily_report(ctx.bot, dest)


@background_telegram
async def job_escalation_check(ctx) -> None:
    """Resume pending deliveries and scheduled escalations independently by case."""
    alert_handler = ctx.bot_data.get("alert_handler")
    if not alert_handler:
        return

    with alert_handler._state_lock:
        snapshot = list(alert_handler._alerts.items())

    async def process(alert_id, record):
        try:
            await alert_handler.process_alert(ctx, alert_id, record, schedule=True)
        except Exception:
            logger.exception("Alert delivery check failed id=%s; will retry", alert_id)

    # The handler bounds concurrent sends, and one failed alert cannot stop
    # processing the other alerts.
    await asyncio.gather(*(process(alert_id, record) for alert_id, record in snapshot))


def register_jobs(app: Application) -> None:
    jq = app.job_queue
    report_time = time(hour=14, minute=30, second=0, tzinfo=MOLDOVA_TZ)
    jq.run_daily(job_daily_report, time=report_time, name="daily_report")
    jq.run_repeating(job_escalation_check, interval=30, first=5, name="escalation_check")
    logger.info("Jobs registered: daily_report @ 14:30 %s, alert delivery check every 30s", MOLDOVA_TIMEZONE_LABEL)
