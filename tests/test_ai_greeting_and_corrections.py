"""Greetings introduce the assistant, and approved corrections decide later answers."""
import gc
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from api import server
from backend.ai.ai_chat_store import ChatStore
from backend.ai.ai_intent import greeting_language, sure_language, tidy_answer
from backend.ai.ai_learning import LearningStore
from backend.ai import ai_settings
from backend.storage.document_state import DocumentState

BOARD = "Current Live Board: 2 active cases\nUnit #308 (high)"
FIX = "Torque hub-piloted wheels to 450-500 lb-ft, then recheck after 50 miles."


class GreetingAndCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(gc.collect)
        folder = Path(self.temp.name)
        self.learning = LearningStore(folder / "learning.sqlite3")
        self.prompts = []

        def model(messages, *_a, **_k):
            self.prompts.append("\n".join(str(m["content"]) for m in messages))
            return "model answer"

        for p in (patch.object(server, "chat_store", ChatStore(folder)), patch.object(server, "learning_store", self.learning),
                  patch.object(server, "load_cases", return_value=[]), patch.object(server, "_ai_settings_store", lambda: DocumentState(folder, "ai-settings", folder / "ai_settings.json", dict)),
                  patch.object(server.fleet_knowledge_store, "matches", return_value=[]),
                  patch.object(server, "_cf_ai", side_effect=model)):
            p.start()
            self.addCleanup(p.stop)
        self.client = server.app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": 101, "name": "Daniel", "role": "developer"}
            sess["workspace_csrf"] = "csrf"

    def ask(self, message, **more):
        res = self.client.post("/api/ai/chat", json={"message": message, **more})
        self.assertEqual(res.status_code, 200, res.get_json())
        return res.get_json()["answer"]

    def correct(self, question, answer, key="feedback:1", source="agent_report", status="approved"):
        evidence = f"Agent question:\n{question}\n\nAI answer (unverified):\nwrong\n\nReport category: other\nAgent reason (awaiting developer review):\nwrong"
        ident = self.learning.capture(key, source, "Unhelpful: chat", evidence)
        self.learning.review(ident, status, answer, "Unhelpful: chat", [], "dev")
        return ident

    def test_greetings_and_tests_introduce_the_assistant(self):
        for text in ("test", "Test!", "testing", "this is a test", "test 123", "hi", "hello there", "what can you do?", "how can you help me", "help"):
            self.assertIn("How can I help?", self.ask(text), text)
            self.assertIn("How can I help?", self.ask(text, board_context=BOARD), text)
        self.assertIn("Cu ce te pot ajuta?", self.ask("Salut!"))
        self.assertIn("Чем могу помочь?", self.ask("тест"))
        self.assertIn("¿En qué puedo ayudarte?", self.ask("hola"))
        self.assertEqual(self.prompts, [])

    def test_real_questions_are_not_greetings(self):
        for text in ("test the ABS sensor", "help with unit 308", "won't start", "pressure test", "hi, unit 308 has an air leak", "308"):
            self.assertEqual(greeting_language(text), "", text)

    def test_a_corrected_greeting_is_answered_with_the_correction(self):
        words = "Hello, I am the Kurtex assistant. Ask me about a unit or a repair."
        self.correct("test", words)
        self.assertEqual(self.ask("Test?", board_context=BOARD), words)
        self.assertIn("How can I help?", self.ask("hello"))

    def test_correction_reaches_the_model_first_for_the_same_or_a_close_question(self):
        self.correct("What is the wheel torque for hub piloted wheels?", FIX)
        for text in ("what is the wheel torque for hub piloted wheels", "wheel torque for hub-piloted wheels please"):
            self.ask(text)
            self.assertIn("APPROVED CORRECTION", self.prompts[-1], text)
            self.assertIn("[L1] Question: What is the wheel torque", self.prompts[-1])
            self.assertIn(FIX, self.prompts[-1])

    def test_correction_outranks_refusals_and_instant_answers(self):
        self.correct("who do I call on weekends", "Call the weekend dispatcher listed in Team Schedule.", "feedback:1")
        self.correct("cases for unit 308", "Also mention that unit 308 was sold and its cases are closed.", "feedback:2")
        for text in ("Who do I call on weekends?", "cases for unit 308"):
            self.assertEqual(self.ask(text), "model answer")
            self.assertIn("APPROVED CORRECTION", self.prompts[-1])
        count = len(self.prompts)
        self.ask("cases for unit 309")
        self.assertEqual(len(self.prompts), count, "another unit must not use the correction")

    def test_unapproved_reports_change_nothing(self):
        self.correct("test", "This text was never approved by anyone here.", status="rejected")
        self.assertIn("How can I help?", self.ask("test"))

    def test_rating_again_keeps_the_approved_correction(self):
        ident = self.correct("wheel torque", FIX, "rating:1")
        self.learning.capture("rating:1", "agent_report", "Helpful: chat", "Agent question:\nwheel torque\n\nAI answer (unverified):\nwrong\n\nAgent rating: up")
        kept = self.learning.correction_for("wheel torque")
        self.assertEqual((kept["id"], kept["content"]), (ident, FIX))

    def save(self, updated_at="", **change):
        body = {"settings": {**ai_settings.DEFAULTS, **change}, "updated_at": updated_at}
        return self.client.put("/api/ai/settings", json=body, headers={"X-Workspace-CSRF": "csrf"})

    def test_settings_control_greeting_refusal_and_prompt(self):
        first = self.save(name="Kurt", greeting={"en": "Welcome to the desk."}, phrases=["Yo Kurt"], refusal={"en": "Only trucks here."},
                          instructions="Always mention the weekend line.", length="detailed")
        self.assertEqual(first.status_code, 200, first.get_json())
        self.correct("test", "An older correction for the test message.")
        for text in ("test", "yo kurt!!"):
            self.assertEqual(self.ask(text), "Welcome to the desk.")
        self.assertIn("**Kurt**", self.ask("Salut"))
        self.assertEqual(self.ask("Tell me a funny joke"), "Only trucks here.")
        self.ask("Why does the ABS sensor keep failing after a wheel seal repair?")
        for part in ("You are Kurt,", "Always mention the weekend line.", "ANSWER LENGTH"):
            self.assertIn(part, self.prompts[-1])
        self.assertNotIn("Kurtex Maintenance AI", self.prompts[-1])

    def test_romanian_chat_stays_romanian_and_gets_no_random_cases(self):
        cases = [{"id": f"c{i}", "unit_number": "", "report_driver": "Colin", "group_name": "GR X", "issue_text": "Maintenance report", "status": "done",
                  "opened_at": f"2026-12-2{i}T10:00:00+00:00", "closed_by_name": "\U0001d53b\U0001d552\U0001d55f"} for i in range(4)]
        with patch.object(server, "load_cases", return_value=cases):
            first = self.client.post("/api/ai/chat", json={"message": "cene esti?"}).get_json()
            self.assertIn("Cu ce te pot ajuta?", first["answer"])
            for text in ("nu inteleg engleza", "pai tu nu ai de spus dar eu nu te inteleg"):
                self.ask(text, chat_id=first["chat_id"])
                self.assertIn("Reply in Romanian", self.prompts[-1])
                self.assertNotIn("Colin", self.prompts[-1])
            self.assertIn("Cu ce te pot ajuta?", self.ask("test", chat_id=first["chat_id"]))
            self.ask("de ce curge antigelul la motor?", chat_id=first["chat_id"])
            self.assertIn("Reply in Romanian", self.prompts[-1])
            self.ask("Why does the engine overheat uphill after a thermostat change?", chat_id=first["chat_id"])
            self.assertIn("Reply in English", self.prompts[-1])
            block = server._format_ai_context_block(server._ai_context("5 recent cases"))
        self.assertIn("No unit recorded", block)
        self.assertNotIn("Unit Unit", block)
        self.assertIn("Closed by: Dan", block)

    def test_language_and_lists(self):
        for text, lang in {"who are you": "en", "unit 308": "", "ok": "", "air leak": "", "¿quién eres?": "es", "что сломано": "ru", "vorbeste romana": "ro", "reply in english": "en", "camionul nu porneste": "ro"}.items():
            self.assertEqual(sure_language(text), lang, text)
        self.assertEqual(tidy_answer("I can help with: * One * Two"), "I can help with:\n- One\n- Two")
        self.assertEqual(tidy_answer("**Bold** and 2 * 3"), "**Bold** and 2 * 3")

    def test_pause_and_switches(self):
        with patch.object(server, "_ai_web_search", return_value={"status": "ok", "results": []}) as web:
            self.save(web_search=False)
            self.ask("Freightliner SPN 5246 FMI 0 check engine", web_search=True)
            web.assert_not_called()
        stamp = self.client.get("/api/ai/settings").get_json()["updated_at"]
        self.assertEqual(self.save(stamp, enabled=False, paused_text="Back on Monday.").status_code, 200)
        count = len(self.prompts)
        for text in ("hi", "Why does the ABS lamp stay on?"):
            self.assertEqual(self.ask(text), "Back on Monday.")
        self.assertEqual(len(self.prompts), count)

    def test_settings_are_checked_and_protected(self):
        self.assertEqual(self.save(length="huge").status_code, 400)
        self.assertEqual(self.save(greeting={"fr": "Bonjour"}).status_code, 400)
        self.assertEqual(self.client.put("/api/ai/settings", json={}).status_code, 403)
        self.assertEqual(self.save(name="One").status_code, 200)
        self.assertEqual(self.save(name="Two").status_code, 409, "a stale page must not overwrite")
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": 7, "name": "Alex", "role": "agent"}
        self.assertEqual(self.client.get("/api/ai/settings").status_code, 403)


if __name__ == "__main__":
    unittest.main()
