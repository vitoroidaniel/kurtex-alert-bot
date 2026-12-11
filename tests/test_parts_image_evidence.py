import unittest
from unittest.mock import patch
from backend.ai.parts.image_evidence import select_unique,alternate_gallery
from backend.storage import parts_intelligence_store as store

class ImageEvidenceTests(unittest.TestCase):
    def test_exact_and_near_duplicate_selection(self):
        sig=0xaaaaaaaaaaaaaaaa
        rows=[("a",sig,1.0,{"id":1}),("a",sig,1.0,{"id":2}),("b",sig^1,1.02,{"id":3}),("c",sig^1,1.5,{"id":4}),("d",0,1.0,{"id":5})]
        self.assertEqual([p["id"] for p in select_unique(rows)],[1,4,5])
    def test_no_unverified_alternate(self):
        with patch.object(store,"evidence",return_value={"cross_references":[]}),patch("backend.ai.parts_ai_lookup.search_part_web") as search:
            with self.assertRaises(ValueError):
                alternate_gallery("TEST-001","Valve","","OTHER-002")
        search.assert_not_called()
    def test_rejected_fingerprint_and_approval(self):
        args=("FPRINT-001","Valve","Example","https://cdn.example/image.jpg")
        store.feedback(*args,"rejected","manager",digest="abc")
        self.assertIn("abc",store.rejected_digests(*args[:3]))
        store.feedback(*args,"approved","manager")
        self.assertNotIn("abc",store.rejected_digests(*args[:3]))
