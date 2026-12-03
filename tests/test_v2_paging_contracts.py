import unittest
from backend.storage.case_sections import section_page
from backend.storage.history_pages import SORTS, decode_cursor, encode_cursor

class V2PagingTests(unittest.TestCase):
    def test_section_bounds(self):
        rows = list(range(123))
        page = section_page(rows, 0, 100)
        self.assertEqual(page["next_offset"], 100)
        tail = section_page(rows, page["next_offset"], 100)
        self.assertEqual(page["items"] + tail["items"], rows)
        self.assertIsNone(tail["next_offset"])
        for offset, limit in [(-1, 50), (0, 101), (0, 0), ("bad", 50)]:
            with self.assertRaises(ValueError):
                section_page(rows, offset, limit)

    def test_cursor_roundtrip(self):
        self.assertEqual(decode_cursor(encode_cursor("2026-12-03", "case-1")), ("2026-12-03", "case-1"))
        self.assertIn("unit", SORTS)
        with self.assertRaises(ValueError):
            decode_cursor("invalid!")
