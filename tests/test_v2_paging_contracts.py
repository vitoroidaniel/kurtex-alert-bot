import json
import tempfile
import unittest
from backend.storage import db
from backend.storage.case_sections import section_page
from backend.storage.history_pages import DONE_WHERE, SORTS, case_unit_key, decode_cursor, encode_cursor, iter_done, page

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

    def test_done_pages_match_streamed_export_and_only_include_board_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            with db.write_tx(directory) as connection:
                for case_id, status, hidden, logged, unit in (
                    ("a", "done", False, True, " #R391 "),
                    ("b", "done", False, True, "R392"),
                    ("c", "done", True, True, "R391"),
                    ("d", "done", False, False, "R391"),
                    ("e", "reported", False, True, "R391"),
                ):
                    record = {"id": case_id, "board_hidden": hidden, "unit_number": unit,
                              "workspace_history": [{"action": "close"}] if logged else []}
                    connection.execute(
                        "INSERT INTO cases(id,status,opened_at,data_json) VALUES(?,?,?,?)",
                        (case_id, status, "2026-11-01", json.dumps(record)),
                    )
            first = page(directory, where=DONE_WHERE, limit=1)
            second = page(directory, where=DONE_WHERE, limit=1, cursor=first["next_cursor"], skip_total=True)
            rows = list(iter_done(directory))
            self.assertEqual(first["total"], 2)
            self.assertIsNone(second["total"])
            self.assertEqual([row["id"] for row in rows], ["b", "a"])
            self.assertEqual(first["records"] + second["records"], rows)
            self.assertEqual(case_unit_key(second["records"][0]), "r391")
