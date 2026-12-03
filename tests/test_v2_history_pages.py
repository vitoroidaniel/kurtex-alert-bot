import tempfile
import unittest
from pathlib import Path
from backend.storage import db
from backend.storage.history_pages import page, encode_cursor, decode_cursor

class V2HistoryPagesTests(unittest.TestCase):
    def test_equal_timestamp_cursor_and_literal_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            with db.write_tx(p) as conn:
                for cid in ("a","b","c"):
                    conn.execute("INSERT INTO cases(id,opened_at,data_json) VALUES(?,?,?)",
                                 (cid,"2026-12-01",'{"id":"'+cid+'"}'))
            one=page(p,where="1=1",limit=2)
            self.assertEqual([r["id"] for r in one["records"]],["c","b"])
            two=page(p,where="1=1",limit=2,cursor=one["next_cursor"],skip_total=True)
            self.assertEqual([r["id"] for r in two["records"]],["a"])
            self.assertFalse(two["has_more"])
            self.assertIsNone(two["total"])
            filtered=page(p,where="1=1",limit=1,match=lambda raw:int('"b"' in raw))
            self.assertEqual(filtered["total"],1)
            self.assertEqual(filtered["records"][0]["id"],"b")
        with self.assertRaises(ValueError):
            decode_cursor("not-a-valid-cursor")
        self.assertEqual(decode_cursor(encode_cursor("","a")),("","a"))
