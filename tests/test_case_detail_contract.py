import unittest

from flask import Flask, session

from api.routes.case_detail import register_with_lookup
from backend.core.case_presentation import fmt_dt, fmt_secs, serialize_case, telegram_media_metadata


class CaseDetailContractTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="isolated-case-detail-test-key")
        self.client = app.test_client()
        self.lookups = []
        self.case = {
            "id": "synthetic-case-1",
            "status": "reported",
            "description": "Synthetic repair",
            "amount": "1,200.50$",
            "notes": "Old note",
            "workspace_history": [{"action": "move"}],
            "workspace_attachments": [{"id": "original"}],
            "media": [["photo", "provider-private-id"], {"kind": "document", "id": "another-private-id", "name": "Invoice"}],
        }

        def lookup(case_id):
            self.lookups.append(case_id)
            if case_id == "synthetic-case-":
                return None, True
            return (self.case, False) if case_id == self.case["id"] else (None, False)

        register_with_lookup(
            app, app.logger, RuntimeError, lookup_case=lookup, viewer=lambda: session.get("user"),
            serialize_case=lambda case: serialize_case(
                case, resolve_category=lambda _case: ("Repair", "manual"),
                can_reassign=lambda _case: True, logger=app.logger,
            ),
            viewer_role=lambda user: user["role"], intelligence_tags=lambda _case: [],
            format_date=fmt_dt, format_duration=fmt_secs, issue_categories=lambda: ["Repair"],
            can_move=lambda _case, _actor: True, telegram_media=telegram_media_metadata,
            normalize_notes=lambda notes: notes, can_manage=lambda _case, _actor: True,
            delete_permissions=lambda _case, role: (True, role == "super_admin"),
            can_edit=lambda _case, _actor: True, revision=lambda _case: "revision-1",
        )

    def sign_in(self, role):
        with self.client.session_transaction() as state:
            state["user"] = {"id": 101, "role": role}

    def test_authentication_and_lookup_errors(self):
        self.assertEqual(self.client.get("/api/case?id=synthetic-case-1").status_code, 401)
        self.assertEqual(self.lookups, [])
        self.sign_in("agent")
        self.assertEqual(self.client.get("/api/case").status_code, 400)
        self.assertEqual(self.client.get("/api/case?id=missing").status_code, 404)
        self.assertEqual(self.client.get("/api/case?id=synthetic-case-").status_code, 409)
        self.assertEqual(self.lookups, ["missing", "synthetic-case-"])

    def test_case_response_preserves_money_and_attachment_metadata(self):
        self.sign_in("agent")
        response = self.client.get("/api/case?id=synthetic-case-1")
        self.assertEqual(response.status_code, 200)
        detail = response.get_json()
        self.assertEqual(detail["full_id"], "synthetic-case-1")
        self.assertEqual(detail["expense_resolution"]["total_cents"], 120050)
        self.assertEqual(detail["amount"], "1,200.50$")
        self.assertEqual(detail["revision"], "revision-1")
        self.assertEqual(detail["workspace_attachments"], [{"id": "original"}])
        self.assertEqual(detail["attachments"], [
            {"name": "Telegram photo 1.jpg", "type": "photo", "index": 0, "previewable": False},
            {"name": "Invoice", "type": "document", "index": 1, "previewable": False},
        ])
        self.assertNotIn("private-id", response.get_data(as_text=True))
        self.assertFalse(detail["can_view_history"])
        self.assertEqual(detail["workspace_history"], [])
        self.assertFalse(detail["can_delete_permanent"])

    def test_manager_keeps_history_and_delete_permission(self):
        self.sign_in("super_admin")
        detail = self.client.get("/api/case?id=synthetic-case-1").get_json()
        self.assertTrue(detail["can_view_history"])
        self.assertTrue(detail["can_delete_permanent"])
        self.assertEqual(detail["workspace_history"], [{"action": "move"}])
