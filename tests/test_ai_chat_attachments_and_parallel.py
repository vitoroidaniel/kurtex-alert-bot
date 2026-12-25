"""A picture belongs to one message, and one slow answer never blocks the next question."""
import threading
import unittest
from unittest.mock import patch

from api import server
from backend.ai import fault_codes
from tests import test_ai_case_search as base

PNG = "data:image/png;base64,iVBORw0KGgo="


class Chat(base.CaseChat):
    def setUp(self):
        super().setUp()
        self.chat = {"id": "a1", "title": "Pic", "messages": [], "attachments": [{"id": "p1", "name": "wo.png", "kind": "image", "mime": "image/png", "data": PNG}]}
        server.chat_store.save("101", [self.chat])

    def send(self, text, ids=(), **more):
        client = server.app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = {"id": 101, "name": "Dan", "role": "developer"}
        return client.post("/api/ai/chat", json={"message": text, "chat_id": "a1", "attachment_ids": list(ids), **more})

    def shown(self):
        return [m.get("attachment_ids") for m in self.client.get("/api/ai/chats/a1").get_json()["messages"] if m["role"] == "user"]

    def test_the_picture_stays_on_its_own_message(self):
        images = []
        with patch.object(server, "_cf_ai", side_effect=lambda *_a, **k: images.append(len(k.get("images") or [])) or "ok"):
            self.send("What's the total?", ["p1"])
            self.send("How many wheel seals?")
            self.send("How much were parts and labor?")
            self.send("Truck T-9001, SPN 3251 FMI 0, red lamp, what should I check?")
            answer = self.send("Show cases for 308").get_json()["answer"]
        self.assertEqual(images, [1, 1, 1, 0])
        self.assertIn("308", answer)
        self.assertEqual(self.shown(), [["p1"], [], [], [], []])

    def test_older_chats_are_shown_right(self):
        self.chat["messages"] = [{"role": r, "content": "x", "attachment_ids": ["p1"]} if r == "user" else {"role": r, "content": "y"} for r in ("user", "assistant") * 3]
        server.chat_store.save("101", [self.chat])
        self.assertEqual(self.shown(), [["p1"], [], []])

    def test_a_slow_answer_blocks_nothing_and_both_are_saved(self):
        server._ai_answering.clear()  # tests that never close their stream leave a ticket
        started, go, out = threading.Event(), threading.Event(), {}

        def slow(*_a, **_k):
            started.set()
            go.wait(10)
            return "slow answer"

        with patch.object(server, "_cf_ai", side_effect=slow):
            worker = threading.Thread(target=lambda: out.update(slow=self.send("What's the total?", ["p1"], request_id="r1").status_code))
            worker.start()
            self.assertTrue(started.wait(10))
            self.assertEqual(self.send("What's the total?", ["p1"], request_id="r1").status_code, 409)
            self.assertEqual(self.send("Show cases for 308", request_id="r2").status_code, 200)
            self.assertEqual(self.client.patch("/api/ai/chats/a1", json={"title": "Renamed"}).status_code, 200)
            go.set()
            worker.join(10)
        self.assertEqual(out["slow"], 200)
        chat = self.client.get("/api/ai/chats/a1").get_json()
        self.assertEqual((chat["title"], len(chat["messages"])), ("Renamed", 4))
        self.assertEqual(server._ai_answering, {})

    def test_a_deleted_chat_stays_deleted(self):
        def model(*_a, **_k):
            server.chat_store.save("101", [])
            return "late"
        with patch.object(server, "_cf_ai", side_effect=model):
            self.assertEqual(self.send("What's the total?", ["p1"]).status_code, 200)
        self.assertEqual(server.chat_store.read("101"), [])

    def test_fault_codes_reach_the_model(self):
        seen = []
        with patch.object(server, "_cf_ai", side_effect=lambda messages, *_a, **_k: seen.append(messages) or "ok"):
            self.send("SPN 3251 FMI 0, red lamp, what should I check?")
        self.assertIn("(DPF) differential pressure. FMI 0: above normal, most severe", "\n".join(str(m["content"]) for m in seen[0]))
        self.assertIn("not confirmed", fault_codes.facts("spn 999999 fmi 3"))
        self.assertEqual(fault_codes.facts("unit 308 air leak"), "")

    def test_suggestions_survive_words_around_the_list(self):
        self.chat["messages"] = [{"id": "u", "role": "user", "content": "q"}, {"id": "m", "role": "assistant", "content": "a"}]
        server.chat_store.save("101", [self.chat])
        with patch.object(server, "_cf_ai", return_value='Here you go:\n["Is the red lamp on?"]'):
            self.assertEqual(self.client.post("/api/ai/chats/a1/suggestions", json={"message_id": "m"}).get_json()["suggestions"], ["Is the red lamp on?"])


if __name__ == "__main__":
    unittest.main()
