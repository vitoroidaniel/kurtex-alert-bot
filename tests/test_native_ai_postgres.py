"""Kurtex AI gives the same answers on PostgreSQL as on SQLite, with the same safety of saved chats."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from native_app_fixture import AGENT, DEVELOPER, MANAGER, OTHER, native_app
from backend.ai import ai_settings
from backend.ai.ai_chat_store import ChatConflict
from backend.core.agent_identity import agent_roster

QUESTIONS = ("board summary", "active board summary", "show recent cases for unit QA-100", "how many open cases are there?", "how much did we spend in total?",
             "top broken trucks", "repairs over $50", "test", "cazuri recente", "write me a poem about love")


class Model:
    model = "fixture"

    def __init__(self):
        self.prompts, self.images, self.during = [], [], None

    def configured(self):
        return True

    def _cf_ai(self, messages, *_, images=None, **__):
        self.prompts.append("\n".join(str(m["content"]) for m in messages))
        self.images.append(images or [])
        if self.during:
            self.during()
        return "Check the brake lining first [L1]."

    def _cf_ai_stream(self, messages, *args, **kwargs):
        yield from self._cf_ai(messages, *args, **kwargs).split(" ")


@unittest.skipUnless(os.environ.get("KURTEX_LOCAL_TEST_PG"), "needs a local PostgreSQL")
class NativeAI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = Model()
        cls.context = native_app(ai_provider=cls.model)
        cls.app, cls.services, sign_in = cls.context.__enter__()
        cls.addClassCleanup(cls.context.__exit__, None, None, None)
        cls.agent, cls.manager, cls.developer, cls.other = map(sign_in, (AGENT, MANAGER, DEVELOPER, OTHER))
        no_embeddings = patch.object(cls.services.knowledge_index, "embed", return_value=None)
        no_embeddings.start()
        cls.addClassCleanup(no_embeddings.stop)

    def setUp(self):
        self.model.during = None
        self.model.prompts.clear()

    def ask(self, message, status=200, browser=None, **more):
        return (browser or self.agent)("POST", "/api/ai/chat", status, json={"message": message, **more})

    def test_the_same_answers_as_on_sqlite(self):
        os.environ.setdefault("BOT_TOKEN", "123456:TEST")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, patch.dict(os.environ, {"DATA_DIR": os.environ.get("DATA_DIR") or folder}):
            from api import server
            from backend.ai.ai_chat_store import ChatStore
            from backend.ai.ai_learning import LearningStore
            cases = self.services.cases.report_candidates()
            self.assertTrue(cases)
            with patch.object(server, "chat_store", ChatStore(folder)), patch.object(server, "learning_store", LearningStore(Path(folder) / "learning.sqlite3")), \
                    patch.object(server, "load_cases", return_value=cases), patch.object(server, "_ai_settings", lambda: ai_settings.load({})), \
                    patch.object(server, "_agent_roster", return_value=agent_roster(self.services.roster.get_all_user_dicts())), \
                    patch.object(server, "validate_registered_web_session", return_value=None, create=True):
                old = server.app.test_client()
                with old.session_transaction() as state:
                    state["user"] = {"id": AGENT, "name": "Alex Agent", "role": "agent"}
                for question in QUESTIONS:
                    expected = old.post("/api/ai/chat", json={"message": question}).get_json()
                    answer = self.ask(question)
                    for key in ("answer", "card", "language", "task", "similar_cases"):
                        self.assertEqual(answer[key], expected[key], (question, key))
        self.assertEqual(self.model.prompts, [])

    def test_a_correction_and_the_cases_reach_the_model(self):
        evidence = "Agent question:\nHow do I inspect the brakes of a trailer?\n\nAI answer (unverified):\nwrong"
        lesson = self.services.learning.capture("rating:qa", "agent_report", "QA", evidence)
        self.services.learning.review(lesson, "approved", "Measure the brake lining before the pushrod travel is adjusted.", "QA", [], "dev")
        first = self.ask("How do I inspect the brakes of a trailer?", request_id="brakes-1")
        self.assertEqual(first["knowledge_sources"][0]["id"], lesson)
        self.assertIn("APPROVED CORRECTION", self.model.prompts[-1])
        self.assertTrue(self.ask("How do I inspect the brakes of a trailer?", request_id="brakes-1")["replayed"])
        self.assertEqual(len(self.model.prompts), 1)
        self.ask("Another question about brakes", 409, request_id="brakes-1")
        self.ask("What about the drum?", 404, browser=self.other, chat_id=first["chat_id"])
        # A new thumbs down must not erase the approved answer.
        self.services.learning.capture("rating:qa", "agent_report", "QA", evidence + " again")
        self.assertTrue(self.services.learning.correction_for("How do I inspect the brakes of a trailer?")["exact"])

    def test_streaming_saves_before_it_is_done(self):
        response = self.ask("Why does the compressor of my truck cycle so often?", stream=True)
        text = response.get_data(as_text=True)
        self.assertIn("event: delta", text)
        done = json.loads(text.split("event: done\ndata: ")[1].split("\n")[0])
        saved = next(c for c in self.services.chats.read(str(AGENT)) if c["id"] == done["chat_id"])
        self.assertEqual(saved["messages"][-1]["id"], done["message_id"])

    def test_two_answers_at_the_same_time_are_both_saved(self):
        chat = self.ask("Why does the brake pedal feel soft on my truck?")["chat_id"]

        def rename():
            self.model.during = None
            chats, revision = self.services.chats.read_versioned(str(AGENT))
            next(c for c in chats if c["id"] == chat)["title"] = "Renamed meanwhile"
            self.services.chats.save(str(AGENT), chats, expected_revision=revision)
        self.model.during = rename
        self.ask("Which brake test is next?", chat_id=chat)
        saved = next(c for c in self.services.chats.read(str(AGENT)) if c["id"] == chat)
        self.assertEqual((saved["title"], len(saved["messages"])), ("Renamed meanwhile", 4))

    def test_another_process_saves_first(self):
        real, calls = self.services.chats.save, []

        def save(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise ChatConflict("changed")
            return real(*args, **kwargs)
        with patch.object(self.services.chats, "save", save):
            chat = self.ask("Why is the brake drum of my trailer hot?")["chat_id"]
        saved = next(c for c in self.services.chats.read(str(AGENT)) if c["id"] == chat)
        self.assertEqual(len(saved["messages"]), 2)

    def test_a_failed_model_changes_nothing_and_tells_the_person(self):
        before = self.services.chats.read(str(AGENT))

        def fail():
            raise RuntimeError("fixture failure")
        self.model.during = fail
        self.assertNotIn("detail", self.ask("Why does the brake chamber leak on my truck?", 503))
        self.assertIn("detail", self.ask("Why does the brake chamber leak on my truck?", 503, browser=self.developer))
        self.assertEqual(self.services.chats.read(str(AGENT)), before)
        self.assertTrue(any(n["title"] == "Kurtex AI unavailable" for n in self.developer("GET", "/api/notifications")["items"]))

    def test_without_access_to_cases_nothing_from_them_is_told(self):
        with patch.object(type(self.services.permissions), "load", return_value={"agent": ["ai_assistant"]}):
            answer = self.ask("show recent cases for unit QA-100")
        self.assertIn("no access to the cases", self.model.prompts[-1])
        self.assertNotIn("Verified Database Records", self.model.prompts[-1])
        self.assertIsNone(answer["card"])

    def test_a_paused_assistant_and_developer_checks(self):
        saved = self.developer("GET", "/api/ai/settings")
        paused = self.developer("PUT", "/api/ai/settings", json={"settings": {**saved["settings"], "enabled": False}, "updated_at": saved["updated_at"]})
        try:
            self.ask("Why does the brake chamber leak on my truck?")
            self.assertEqual(self.model.prompts, [])
        finally:
            self.developer("PUT", "/api/ai/settings", json={"settings": {**saved["settings"], "enabled": True}, "updated_at": paused["updated_at"]})
        self.agent("POST", "/api/ai/test", 403)
        self.assertTrue(self.developer("POST", "/api/ai/test")["ok"])

    def test_knowledge_is_found_and_cited(self):
        item = self.developer("POST", "/api/ai/knowledge", 201, json={"title": "Slack adjuster", "content": "Slack adjuster stroke of a long stroke chamber is two and a half inches."})
        try:
            for _ in range(2):  # the second search counts up what the first one stored
                with patch.object(self.model, "_cf_ai", side_effect=lambda messages, *_, **__: self.model.prompts.append(str(messages)) or "It is 2.5 inches [K1]."):
                    answer = self.ask("What is the slack adjuster stroke of a long stroke chamber?")
                self.assertEqual([k["id"] for k in answer["knowledge_sources"]], [item["id"]])
        finally:
            self.developer("DELETE", "/api/ai/knowledge/" + item["id"])

    def test_a_long_report_gets_a_headline_once(self):
        case = next(c for c in self.services.cases.report_candidates() if not c.get("is_test"))
        url = "/api/case-summary?id=" + case["id"]
        text = "The driver says that the brakes of the trailer smoke after every long hill"
        with patch.object(self.services.cases, "get_case_or_prefix", return_value=({**case, "issue_text": text}, False)):
            for _ in range(2):
                self.assertEqual(self.agent("GET", url), {"summary": "Check the brake lining first", "ai": True})
        self.assertEqual(len(self.model.prompts), 1)

    def test_related_cases_use_real_ids_only(self):
        case = self.services.cases.report_candidates()[0]
        reply = json.dumps({"matches": [{"id": case["id"], "score": 95, "reason": "same part"}, {"id": "invented", "score": 99}]})
        with patch.object(self.model, "_cf_ai", return_value=reply):
            items = self.agent("POST", "/api/ai/related_cases", json={"part": {"name": case.get("issue_text") or "Brake"}})["items"]
        self.assertNotIn("invented", [item["case"]["full_id"] for item in items])


if __name__ == "__main__":
    unittest.main()
