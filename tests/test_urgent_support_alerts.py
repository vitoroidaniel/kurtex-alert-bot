"""Unit tests for AI-triaged urgent Telegram alerts on support ticket creation."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from backend.ai.urgent_ticket_alerts import (
    dispatch_urgent_ticket_alert,
    evaluate_urgent_ticket,
    extract_impact,
    format_urgent_ticket_html,
    resolve_developer_chat_ids,
)

ROOT = Path(__file__).resolve().parents[1]


def _sample_ticket(**overrides):
    base = {
        "id": "fb-a1b2c3d4",
        "user_id": 5001,
        "user_name": "Elena V",
        "username": "elenav",
        "user_role": "agent",
        "category": "bug",
        "message": "Live Board throws HTTP 500 when saving a case.\n\nImpact: Blocking work",
        "diagnostics": {"page": "live_board", "browser": "Chrome 132"},
        "created_at": "2026-12-03T01:00:00+00:00",
    }
    base.update(overrides)
    return base


class UrgentTicketAlertsTests(unittest.TestCase):
    def test_extract_impact_from_explicit_or_message(self):
        self.assertEqual(extract_impact("Blocking work", "Body"), "Blocking work")
        self.assertEqual(
            extract_impact("", "Broken save button\n\nImpact: Major inconvenience"),
            "Major inconvenience",
        )
        self.assertEqual(extract_impact("", "No impact line here"), "")

    def test_cosmetic_ui_and_suggestions_are_skipped_without_ai(self):
        ai_called = False

        def fail_if_called(*_a, **_kw):
            nonlocal ai_called
            ai_called = True
            return '{"urgent": true, "severity": "critical", "reason": "should not run"}'

        ui_ticket = _sample_ticket(
            category="ui",
            message="The sidebar badge looks slightly misaligned on dark mode.\n\nImpact: Minor issue",
        )
        res_ui = evaluate_urgent_ticket(ui_ticket, impact="Minor issue", ai_fn=fail_if_called)
        self.assertFalse(res_ui["urgent"])
        self.assertEqual(res_ui["source"], "skip")

        sug_ticket = _sample_ticket(
            category="suggestion",
            message="Please add a CSV export button.\n\nImpact: Blocking work",
        )
        res_sug = evaluate_urgent_ticket(sug_ticket, impact="Blocking work", ai_fn=fail_if_called)
        self.assertFalse(res_sug["urgent"])
        self.assertEqual(res_sug["source"], "skip")
        self.assertFalse(ai_called)

    def test_blocking_bug_fast_path_alerts_even_without_ai(self):
        delivered = []

        def fake_send(token, chat_id, text, reply_markup=None):
            delivered.append((token, chat_id, text, reply_markup))
            return True

        users = [
            {"id": 1001, "name": "Daniel", "role": "developer"},
            {"id": 1002, "name": "Ops Manager", "role": "super_admin"},
            {"id": 1003, "name": "Agent Sam", "role": "agent"},
        ]
        res = dispatch_urgent_ticket_alert(
            _sample_ticket(),
            impact="Blocking work",
            bot_token="123:test-token",
            users=users,
            ai_fn=None,
            dashboard_url="https://desktop.kurtex.app",
            send_fn=fake_send,
        )
        self.assertTrue(res["urgent"])
        self.assertEqual(res["severity"], "critical")
        self.assertEqual(res["sent"], 1)
        self.assertEqual(len(delivered), 1)
        token, chat_id, html_text, markup = delivered[0]
        self.assertEqual(token, "123:test-token")
        self.assertEqual(chat_id, 1001)
        self.assertIn("#fb-a1b2c3d4", html_text)
        self.assertIn("CRITICAL", html_text)
        self.assertIn("Bug / Error", html_text)
        self.assertEqual(
            markup["inline_keyboard"][0][0]["url"],
            "https://desktop.kurtex.app/bot-issues",
        )

    def test_help_request_work_stopper_classified_by_ai_sends_alert(self):
        delivered = []

        def fake_ai(_messages, **_kw):
            return json.dumps({
                "urgent": True,
                "severity": "high",
                "reason": "Dispatcher cannot access shift alerts during active operations.",
            })

        def fake_send(token, chat_id, text, reply_markup=None):
            delivered.append((chat_id, text))
            return True

        ticket = _sample_ticket(
            category="help",
            message="I cannot see any incoming dispatch alerts on my account right now, active truck waiting.",
        )
        res = dispatch_urgent_ticket_alert(
            ticket,
            impact="Major inconvenience",
            bot_token="123:test-token",
            users=[{"id": 777, "role": "developer"}],
            ai_fn=fake_ai,
            send_fn=fake_send,
        )
        self.assertTrue(res["urgent"])
        self.assertEqual(res["severity"], "high")
        self.assertEqual(res["source"], "ai")
        self.assertEqual(res["sent"], 1)
        self.assertIn("Dispatcher cannot access shift alerts", delivered[0][1])

    def test_non_urgent_bug_rejected_by_ai_does_not_spam(self):
        delivered = []

        def fake_ai(_messages, **_kw):
            return '```json\n{"urgent": false, "severity": "normal", "reason": "Minor tooltip glitch with workaround."}\n```'

        ticket = _sample_ticket(
            category="bug",
            message="Tooltip text flickers briefly when hovering the calendar icon.\n\nImpact: Minor issue",
        )
        res = dispatch_urgent_ticket_alert(
            ticket,
            impact="Minor issue",
            bot_token="123:test-token",
            users=[{"id": 777, "role": "developer"}],
            ai_fn=fake_ai,
            send_fn=lambda *a, **kw: delivered.append(a) or True,
        )
        self.assertFalse(res["urgent"])
        self.assertEqual(res["sent"], 0)
        self.assertEqual(delivered, [])

    def test_ai_exception_falls_back_safely_without_crashing(self):
        def broken_ai(*_a, **_kw):
            raise RuntimeError("Workers AI timeout")

        # Major impact + outage keyword triggers safe fallback alert
        urgent_ticket = _sample_ticket(
            category="bug",
            message="Dashboard shows white screen and error 500 when opening cases.",
        )
        res_urgent = evaluate_urgent_ticket(
            urgent_ticket, impact="Major inconvenience", ai_fn=broken_ai
        )
        self.assertTrue(res_urgent["urgent"])
        self.assertEqual(res_urgent["source"], "fallback")

        # Routine bug without outage keywords does NOT spam when AI is down
        minor_ticket = _sample_ticket(
            category="bug",
            message="Date label shows yesterday on old archived record.",
        )
        res_minor = evaluate_urgent_ticket(
            minor_ticket, impact="Minor issue", ai_fn=broken_ai
        )
        self.assertFalse(res_minor["urgent"])

    def test_env_chat_ids_override_and_html_escaping(self):
        with patch.dict(os.environ, {"URGENT_SUPPORT_CHAT_IDS": "9001, 9002, invalid, 9001"}):
            self.assertEqual(resolve_developer_chat_ids([{"id": 1, "role": "developer"}]), [9001, 9002])

        ticket = _sample_ticket(user_name="<b>Hack</b>", message="Error <script>alert(1)</script>")
        html_text, _ = format_urgent_ticket_html(
            ticket,
            {"severity": "high", "impact": "Blocking work", "reason": "Crash <tag>"},
        )
        self.assertNotIn("<script>", html_text)
        self.assertIn("&lt;script&gt;", html_text)
        self.assertIn("&lt;b&gt;Hack&lt;/b&gt;", html_text)

    def test_support_routes_wire_background_urgent_alert_and_parse_cleanly(self):
        source = (ROOT / "api" / "routes" / "support.py").read_text(encoding="utf-8")
        server = (ROOT / "api" / "server.py").read_text(encoding="utf-8")
        self.assertIn("register_support_routes(", server)
        ast.parse(source)
        self.assertIn("from backend.ai.urgent_ticket_alerts import dispatch_urgent_ticket_alert", source)
        self.assertIn("urgent-ticket-alert-", source)
        self.assertNotIn("def _notify_feedback_reporter(", source)


if __name__ == "__main__":
    unittest.main()
