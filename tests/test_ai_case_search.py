"""The assistant understands what is asked, in any of its languages, and only shows cases that match."""
import gc
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from backend.ai.workers_ai_client import WorkersAI
from api import server
from backend.ai import alarm_codes, case_answers, case_search
from backend.ai.ai_chat_store import ChatStore

ROWS = [("308", "truck", "Hub cap leak", "open", "2026-12-09", "Bryan Caple", "Dan"), ("308", "truck", "Check engine light", "done", "2026-12-05", "Bryan Caple", "Dan"),
        ("R464", "trailer", "Air Leak From Tandem Air Bag", "done", "2026-12-20", "Luis Silva", "Andrei"), ("340", "truck", "Ripped off air line", "open", "2026-12-11", "Colin Moe", "Andrei"),
        ("428", "truck", "Damaged red air line", "done", "2026-11-08", "Colin Moe", "Dan"), ("R168", "trailer", "Flat tire", "open", "2026-12-03", "Colin Moe", "Dan"),
        ("256", "truck", "Damaged mirror", "done", "2026-12-12", "Colin Moe", "Dan"), ("99", "truck", "Air leak", "open", "2026-12-21", "Tester", "Dan")]
CASES = [{"id": f"c{i}", "unit_number": u, "vehicle_type": v, "issue_text": t, "status": s, "opened_at": d + "T15:00:00+00:00", "report_driver": n, "agent_name": a,
          "group_name": "Testing" if n == "Tester" else "GR " + n} for i, (u, v, t, s, d, n, a) in enumerate(ROWS)]
TODAY = date(2026, 12, 24)


class CaseSearch(unittest.TestCase):
    def units(self, text, *earlier):
        plan = case_search.understand(text, earlier, CASES[:-1], TODAY)
        return plan, [c["unit_number"] for c in case_search.find(plan, CASES[:-1], lambda c: c["status"] == "open")]

    def test_the_same_search_in_four_languages(self):
        for text in ("5 recent air leak cases", "pierdere de aer 5 caseuri recente", "покажи последние 5 кейсов утечка воздуха", "últimos 5 casos de fuga de aire"):
            plan, units = self.units(text)
            self.assertEqual((plan["kind"], plan["count"], plan["units"], units), ("list", 5, [], ["R464", "340", "428"]), text)

    def test_filters(self):
        for text, want in {"cazuri deschise la remorci": ["R168"], "cases for Bryan Caple": ["308", "308"], "cases with miror": ["256"], "unit 308 air leak cases": [],
                           "how many air leak cases this month": ["R464", "340"], "cases from the last 7 days": ["R464"], "not related to unit 308, open cases": ["340", "R168"]}.items():
            self.assertEqual(self.units(text)[1], want, text)

    def test_a_unit_is_kept_only_when_the_person_refers_to_it(self):
        self.assertEqual(self.units("5 recent cases for it", "check unit 308")[0]["units"], ["308"])
        self.assertEqual(self.units("ultimele cazuri pentru unitatea asta", "308")[0]["units"], ["308"])
        for text in ("5 recent cases", "pierdere de aer 5 cazuri recente", "flat tire cases"):
            self.assertEqual(self.units(text, "check unit 308")[0]["units"], [], text)
        self.assertEqual(self.units("doar cele deschise", "cazuri cu pierdere de aer")[1], ["340"])

    def test_questions_that_need_thinking_and_codes(self):
        for text in ("pierdere de aer", "cum repar o pierdere de aer?", "Why does the engine overheat uphill?", "SPN 308 FMI 5", "remorca pierde aer la supapa"):
            plan = self.units(text)[0]
            self.assertEqual((plan["kind"], plan["units"]), ("advice", []), text)

    def test_a_model_can_not_add_a_unit_nobody_wrote(self):
        plan = self.units("cazuri cu zgomot ciudat")[0]
        self.assertEqual(plan["unknown"], ["zgomot", "ciudat"])
        read = case_search.apply_model(plan, {"kind": "list", "units": ["308"], "words": ["noise"], "topics": ["nonsense"]}, "cazuri cu zgomot ciudat")
        self.assertEqual((read["units"], read["words"], read["topics"]), ([], ["noise"], []))

    def test_similar_cases_share_the_problem(self):
        found = case_search.similar("trailer has an air leak and the light is on", CASES[:-1])
        self.assertNotIn("Hub cap leak", [c["issue_text"] for c in found])
        self.assertEqual(case_search.similar("what is the plan for tomorrow", CASES), [])

    def test_unclear_words_are_said_not_ignored(self):
        plan = self.units("cazuri cu zgomot ciudat")[0]
        self.assertIn("zgomot ciudat", case_answers.answer(plan, [], "ro"))


class CaseChat(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(gc.collect)
        self.addCleanup(self.temp.cleanup)
        for p in (patch.object(server, "chat_store", ChatStore(Path(self.temp.name))), patch.object(server, "load_cases", return_value=CASES),
                  patch.object(server.learning_store, "matches", return_value=[]), patch.object(server.learning_store, "correction_for", return_value=None),
                  patch.object(server.fleet_knowledge_store, "matches", return_value=[]), patch.object(server.learning_store, "capture_chat", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.client = server.app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": 101, "name": "Dan", "role": "developer"}

    def ask(self, text, chat_id=""):
        return self.client.post("/api/ai/chat", json={"message": text, "chat_id": chat_id}).get_json()

    def test_the_reported_conversation(self):
        """A greeting must not make the assistant think that the person asked about a unit."""
        with patch.object(server, "_cf_ai") as model:
            first = self.ask("Salut")
            self.assertNotRegex(first["answer"], r"\b308\b")
            chat = first["chat_id"]
            self.assertIn("Bine", self.ask("ce faci?", chat)["answer"])
            answer = self.ask("pierdere de aer 5 caseuri recente", chat)["answer"]
            model.assert_not_called()
        self.assertIn("3 cazuri găsite", answer)
        self.assertIn("ai cerut 5", answer)
        self.assertLess(answer.index("R464"), answer.index("340"))
        for wrong in ("308", "Check engine", "Hub cap", "Unit 99"):
            self.assertNotIn(wrong, answer)

    def test_handover_lists_my_open_cases(self):
        answer = self.ask("Prepare a shift handover from my unresolved cases, pending repairs and follow-ups. Include case references and flag missing information.")["answer"]
        self.assertIn("Shift handover: 2 matching cases", answer)
        self.assertIn("Missing: shop, cost, notes", answer)
        self.assertNotIn("340", answer)

    def test_advice_gets_only_matching_evidence(self):
        seen = []
        with patch.object(server, "_cf_ai", side_effect=lambda messages, *_a, **_k: seen.append(messages) or "ok"):
            chat = self.ask("Salut")["chat_id"]
            self.ask("remorca pierde aer, ce verific?", chat)
        prompt = "\n".join(m["content"] for m in seen[-1])
        self.assertIn("Reply in Romanian", prompt)
        self.assertIn("Ripped off air line", prompt)
        for wrong in ("308", "Flat tire", "Damaged mirror", "ultimele 5 cazuri"):
            self.assertNotIn(wrong, prompt)

    def test_the_next_model_takes_over_before_any_text(self):
        with patch.object(server, "KURTEX_AI_CHAT_MODEL", "big"), patch.object(server, "KURTEX_AI_MODEL", "mid"), patch.object(server, "KURTEX_AI_FAST_TEXT_MODEL", "mid"):
            self.assertEqual(server._cf_models([], True), ["big", "mid"])
            self.assertEqual(server._cf_models([], False), ["mid"])
            self.assertEqual(server._cf_models([], "other")[1:], ["big", "mid"])

    def test_a_model_that_only_thinks_is_replaced(self):
        class Reply:
            headers = {"Content-Type": "text/event-stream"}
            def __init__(self, lines): self.lines = lines
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def __iter__(self): return iter(self.lines)
        thinking = Reply([b'data: {"choices":[{"delta":{"reasoning":"hm"}}]}'] * 3)
        writing = Reply([b'data: {"choices":[{"delta":{"content":"Check the hose."}}]}', b"data: [DONE]"])
        clock = iter([0, 5, 20, 21, 22, 23])
        with patch.object(WorkersAI, "models", return_value=["slow", "good"]), patch.object(WorkersAI, "_cf_ai_prepare"), \
                patch.object(server.urllib.request, "urlopen", side_effect=[thinking, writing]), patch.object(server.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual("".join(server._cf_ai_stream([])), "Check the hose.")

    def test_alarm_codes_come_from_the_published_list(self):
        self.assertIn('Alarm 63: on a Thermo King unit this is "Engine stopped"', alarm_codes.facts("why would a reefer show alarm 63?"))
        self.assertIn("not in the Thermo King list", alarm_codes.facts("cod alarma 777 la reefer"))
        for text in ("SPN 63 FMI 3 alarm", "5 recent reefer cases", "unit 63 air leak"):
            self.assertEqual(alarm_codes.facts(text), "", text)


if __name__ == "__main__":
    unittest.main()
