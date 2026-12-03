from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from flask import Flask, session, jsonify, abort
from api.runtime import RuntimeSettings, register_runtime


class RequestBoundaryTests(TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "test-secret"
        register_runtime(self.app, RuntimeSettings(Path("/tmp"), 8080, 16, 120, 25, True))
        self.app.add_url_rule("/api/test-role", view_func=lambda: jsonify(role=session["user"]["role"]))
        self.client = self.app.test_client()
        with self.client.session_transaction() as s:
            s["user"] = {"id": 42, "role": "developer"}

    def test_revoked_session_cannot_reach_handler(self):
        with patch("backend.storage.user_store.get_user", return_value=None):
            self.assertEqual(self.client.get("/api/test-role").status_code, 403)

    def test_role_refresh(self):
        with patch("backend.storage.user_store.get_user", return_value={"role": "agent"}):
            self.assertEqual(self.client.get("/api/test-role").json["role"], "agent")

    def test_identity_failure_returns_503(self):
        with patch("backend.storage.user_store.get_user", side_effect=RuntimeError("private failure")):
            response = self.client.get("/api/test-role")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private failure", response.get_data(as_text=True))
            self.assertTrue(response.json["request_id"])

    def test_invalid_json_envelopes_are_rejected(self):
        self.app.add_url_rule("/api/test-json", endpoint="test_json", view_func=lambda: jsonify(ok=True), methods=["POST"])
        with patch("backend.storage.user_store.get_user", return_value={"role":"agent"}):
            for raw in ("null", "[]", "123", '"text"', "{broken"):
                response = self.client.post("/api/test-json", data=raw, content_type="application/json")
                self.assertEqual(response.status_code, 400, raw)
            self.assertEqual(self.client.post("/api/test-json", json={"ok":True}).status_code, 200)
