"""Regression coverage for lost group alerts and durable Telegram delivery."""

import asyncio
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.core.app_time import parse_timestamp, utc_now

# Imports initialize the legacy data directory. Keep that path disposable in CI and locally.
_fixture = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_fixture.cleanup)
with patch.dict(os.environ, {"BOT_TOKEN":"123456:TESTTOKEN","DATA_DIR":_fixture.name}):
    from backend.storage import case_store
    from bot_app.handlers import alert_handler as alerts
from bot_app.handlers.alert_delivery import (
    issue_key, same_recent_issue, source_alert_id, retry_delay,
)
from telegram.error import BadRequest, NetworkError


class AlertPolicyTests(unittest.TestCase):
    def test_cooldown_scoped_to_group_and_identifiable_issue(self):
        now = utc_now()
        key = issue_key(-1001, None, "#repairs tire puncture")
        record = {"issue_key": key, "created_at": now.isoformat(), "taken_by": None}
        self.assertTrue(same_recent_issue(record, key, now, parse_timestamp))
        self.assertFalse(same_recent_issue(record, issue_key(-1002, None, "#repairs tire puncture"), now, parse_timestamp))
        self.assertFalse(same_recent_issue(record, issue_key(-1001, None, "#repairs alternator"), now, parse_timestamp))
        self.assertIsNone(issue_key(-1001, None, "#repairs"))
        self.assertFalse(same_recent_issue(record, key, now + timedelta(minutes=6), parse_timestamp))
        record["taken_by"] = [1, "Agent"]
        self.assertFalse(same_recent_issue(record, key, now, parse_timestamp))

    def test_message_idempotency_and_retry_bound(self):
        self.assertEqual(source_alert_id(-1001, 42), source_alert_id(-1001, 42))
        self.assertNotEqual(source_alert_id(-1001, 42), source_alert_id(-1002, 42))
        self.assertNotEqual(source_alert_id(-1001, 42), source_alert_id(-1001, 43))
        self.assertEqual([retry_delay(i) for i in range(1, 9)], [30, 60, 120, 240, 300, 300, 300, 300])


class AlertDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        storage = patch.object(case_store, "_storage_dir", return_value=self.dir)
        storage.start()
        self.addCleanup(storage.stop)
        for name in ("get_on_shift_admins", "get_all_admins"):
            p = patch.object(alerts, name, return_value=[{"id": 11}, {"id": 12}])
            p.start()
            self.addCleanup(p.stop)
        self.bot = SimpleNamespace(send_photo=AsyncMock(), delete_message=AsyncMock())
        self.ctx = SimpleNamespace(bot=self.bot)
        self.send = AsyncMock(side_effect=lambda bot, recipient, *a, **kw: SimpleNamespace(message_id=1000 + recipient))
        p = patch.object(alerts, "safe_send_message", self.send)
        p.start()
        self.addCleanup(p.stop)
        self.handler = alerts.AlertHandler()

    async def drain(self, handler=None):
        handler = handler or self.handler
        if handler._bg_tasks:
            await asyncio.gather(*list(handler._bg_tasks))

    def update(self, chat, mid, text="#repairs", reply=None):
        msg = SimpleNamespace(
            text=text, caption=None, photo=[], sender_chat=None, message_id=mid,
            message_thread_id=None, reply_to_message=SimpleNamespace(message_id=reply) if reply else None,
        )
        return SimpleNamespace(
            effective_chat=SimpleNamespace(id=chat, title=f"Truck {chat}"),
            effective_user=SimpleNamespace(id=7, first_name="Dispatcher", last_name="", username="agent", is_bot=False),
            effective_message=msg,
        )

    async def test_same_sender_two_groups_and_bare_new_tag_are_all_delivered(self):
        await self.handler.handle(self.update(-1001, 42), self.ctx)
        await self.handler.handle(self.update(-1002, 42), self.ctx)
        await self.handler.handle(self.update(-1001, 43), self.ctx)
        await self.drain()
        self.assertEqual(len(case_store.load_active_alerts()), 3)
        self.assertEqual(self.send.await_count, 6)

    async def test_identical_reply_nudges_only_same_group(self):
        await self.handler.handle(self.update(-1001, 42, reply=40), self.ctx)
        await self.drain()
        await self.handler.handle(self.update(-1001, 43, reply=40), self.ctx)
        await self.drain()
        self.assertEqual(len(case_store.load_active_alerts()), 1)
        self.assertEqual(self.send.await_count, 4)
        await self.handler.handle(self.update(-1002, 43, reply=40), self.ctx)
        await self.drain()
        self.assertEqual(len(case_store.load_active_alerts()), 2)

    async def test_duplicate_source_after_restart_does_not_create_or_reset_case(self):
        update = self.update(-1001, 42)
        await self.handler.handle(update, self.ctx)
        await self.drain()
        aid = source_alert_id(-1001, 42)
        case_store.assign_case(aid, 11, "Agent", None)
        case_store.delete_active_alert(aid)
        restarted = alerts.AlertHandler()
        restarted.load_from_disk()
        self.send.reset_mock()
        await restarted.handle(update, self.ctx)
        await self.drain(restarted)
        self.assertEqual(case_store.get_case(aid)["agent_id"], 11)
        self.assertEqual(self.send.await_count, 0)

    async def test_partial_delivery_retries_failed_recipient_after_restart(self):
        async def first(bot, recipient, *args, **kwargs):
            if recipient == 12:
                raise NetworkError("temporary test failure")
            return SimpleNamespace(message_id=111)
        self.send.side_effect = first
        await self.handler.handle(self.update(-1001, 42), self.ctx)
        await self.drain()
        aid = source_alert_id(-1001, 42)
        pending = case_store.load_active_alerts()[aid]["initial_delivery"]
        self.assertEqual(pending["pending"], [12])
        self.assertEqual(pending["delivered"], [11])
        restarted = alerts.AlertHandler()
        restarted.load_from_disk()
        record = restarted._alerts[aid]
        record["initial_delivery"]["next_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
        self.send.reset_mock(side_effect=True)
        self.send.side_effect = lambda bot, recipient, *a, **kw: SimpleNamespace(message_id=222)
        await restarted.process_alert(self.ctx, aid, record, schedule=False)
        self.assertEqual([c.args[1] for c in self.send.await_args_list], [12])
        saved = case_store.load_active_alerts()[aid]
        self.assertNotIn("initial_delivery", saved)
        self.assertEqual(saved["recipients"], {"11": [111], "12": [222]})

    async def test_total_escalation_failure_does_not_increment_round(self):
        await self.handler.handle(self.update(-1001, 42), self.ctx)
        await self.drain()
        aid = source_alert_id(-1001, 42)
        record = self.handler._alerts[aid]
        record["created_at"] = (utc_now() - timedelta(minutes=11)).isoformat()
        self.send.side_effect = NetworkError("temporary test failure")
        await self.handler.process_alert(self.ctx, aid, record, schedule=True)
        saved = case_store.load_active_alerts()[aid]
        self.assertEqual(saved["escalation_count"], 0)
        self.assertIsNone(saved["last_escalated_at"])
        self.assertEqual(saved["escalation_delivery"]["pending"], [11, 12])
        self.assertEqual(case_store.get_case(aid)["status"], "missed")
        record["escalation_delivery"]["next_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
        self.send.side_effect = lambda bot, recipient, *a, **kw: SimpleNamespace(message_id=4000 + recipient)
        await self.handler.process_alert(self.ctx, aid, record, schedule=True)
        saved = case_store.load_active_alerts()[aid]
        self.assertEqual(saved["escalation_count"], 1)
        self.assertNotIn("escalation_delivery", saved)

    async def test_partial_escalation_does_not_count_same_round_twice(self):
        await self.handler.handle(self.update(-1001, 42), self.ctx)
        await self.drain()
        aid = source_alert_id(-1001, 42)
        record = self.handler._alerts[aid]
        record["created_at"] = (utc_now() - timedelta(minutes=11)).isoformat()
        async def first(bot, recipient, *args, **kwargs):
            if recipient == 12:
                raise NetworkError("temporary test failure")
            return SimpleNamespace(message_id=321)
        self.send.side_effect = first
        await self.handler.process_alert(self.ctx, aid, record, schedule=True)
        self.assertEqual(record["escalation_count"], 1)
        self.assertEqual(record["escalation_delivery"]["pending"], [12])
        self.send.reset_mock(side_effect=True)
        self.send.side_effect = lambda bot, recipient, *a, **kw: SimpleNamespace(message_id=322)
        record["escalation_delivery"]["next_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
        await self.handler.process_alert(self.ctx, aid, record, schedule=True)
        self.assertEqual(record["escalation_count"], 1)
        self.assertEqual([c.args[1] for c in self.send.await_args_list], [12])
        self.assertNotIn("escalation_delivery", record)

    async def test_photo_rejection_falls_back_to_text(self):
        update = self.update(-1001, 42)
        update.effective_message.photo = [SimpleNamespace(file_id="photo", file_unique_id="photo-unique")]
        self.bot.send_photo.side_effect = BadRequest("invalid photo")
        await self.handler.handle(update, self.ctx)
        await self.drain()
        aid = source_alert_id(-1001, 42)
        self.assertEqual(self.bot.send_photo.await_count, 2)
        self.assertEqual(self.send.await_count, 2)
        self.assertNotIn("initial_delivery", case_store.load_active_alerts()[aid])

    async def test_no_recipients_remains_queued(self):
        with patch.object(alerts, "get_on_shift_admins", return_value=[]), patch.object(alerts, "get_all_admins", return_value=[]):
            await self.handler.handle(self.update(-1001, 42), self.ctx)
            await self.drain()
        aid = source_alert_id(-1001, 42)
        saved = case_store.load_active_alerts()[aid]["initial_delivery"]
        self.assertIsNone(saved["pending"])
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(self.send.await_count, 0)

    async def test_case_and_queue_rollback_together(self):
        aid = source_alert_id(-1001, 42)
        with patch.object(case_store, "_upsert_active_alert_row", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                await self.handler.handle(self.update(-1001, 42), self.ctx)
        self.assertIsNone(case_store.get_case(aid))
        self.assertNotIn(aid, case_store.load_active_alerts())
        self.assertEqual(self.send.await_count, 0)

    async def test_assigned_case_cannot_be_resurrected_by_retry(self):
        self.send.side_effect = NetworkError("temporary test failure")
        await self.handler.handle(self.update(-1001, 42), self.ctx)
        await self.drain()
        aid = source_alert_id(-1001, 42)
        record = self.handler._alerts[aid]
        case_store.assign_case(aid, 11, "Agent", None)
        case_store.delete_active_alert(aid)
        record["initial_delivery"]["next_at"] = (utc_now() - timedelta(seconds=1)).isoformat()
        self.send.reset_mock()
        await self.handler.process_alert(self.ctx, aid, record, schedule=False)
        self.assertEqual(self.send.await_count, 0)
        self.assertNotIn(aid, case_store.load_active_alerts())


if __name__ == "__main__":
    unittest.main()
