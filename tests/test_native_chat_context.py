import unittest
from types import SimpleNamespace
from backend.ai.native_chat_context import request_context,fingerprint,selected_attachments,attachment_context
class ContextTests(unittest.TestCase):
    def test_owner_scoped_and_fingerprint(self):
        a={"id":"owned","kind":"document","content":"fixture"}
        self.assertEqual(selected_attachments({"attachments":[a]},["owned"]),[a])
        with self.assertRaises(LookupError):selected_attachments({"attachments":[a]},["other"])
        self.assertNotEqual(fingerprint("question",request_context({})),fingerprint("question",request_context({"web_search":True})))
        for data in ({"attachment_ids":"x"},{"web_search":"yes"},{"action_context":{"id":"x"}},{"knowledge_ids":[1]}):
            with self.assertRaises(ValueError):request_context(data)
    def test_bounded_image_and_audio(self):
        raw=b"\xff\xd8\xfffixture"
        store=SimpleNamespace(read_blob=lambda _:raw)
        attachment={"kind":"image","blob":"a"*64,"mime":"image/jpeg"}
        evidence,images=attachment_context(store,[attachment,{"kind":"audio","transcript":"fixture"}])
        self.assertEqual(len(images),1)
        self.assertTrue(images[0].startswith("data:image/jpeg;base64,"))
        self.assertEqual(evidence[1]["transcript"],"fixture")
        with self.assertRaises(ValueError):attachment_context(store,[{**attachment,"mime":"text/html"}])
        with self.assertRaises(ValueError):attachment_context(store,[attachment]*9)
