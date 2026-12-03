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


class PostgresHistoryCursorTests(unittest.TestCase):
    def test_cursor_uses_database_order_and_preserves_exact_total(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from backend.storage.history_pages import postgres_page

        class FakeConnection:
            def __init__(self):
                self.queries = []

            @contextmanager
            def stream(self, query, params, *, batch_size):
                self.queries.append((query, tuple(params)))
                records = [
                    {"opened_at": "2026", "id": "z", "data_json": '{"id":"z"}'},
                    {"opened_at": "2026", "id": "a", "data_json": '{"id":"a"}'},
                ]
                # Emulate a database collation where z sorts before the boundary
                # despite Python comparing z greater than a.
                if "AS eligible" in query:
                    records[0]["eligible"] = True
                    records[1]["eligible"] = False
                elif "(opened_at,id)<" in query:
                    records = records[:1]
                yield iter(records)

        for skip_total in (True, False):
            conn = FakeConnection()
            with patch("backend.storage.history_pages.db.read_conn", return_value=_fake_read(conn)):
                result = postgres_page(None, where="1=1", params=(), limit=1,
                    offset=0, boundary=("2026", "a"), skip_total=skip_total,
                    match=lambda raw: True, sort="newest")
            self.assertEqual(result["records"], [{"id": "z"}])
            self.assertEqual(result["total"], None if skip_total else 2)
            self.assertFalse(result["has_more"])
            self.assertEqual(len(conn.queries), 1)
            self.assertIn("(opened_at,id)<", conn.queries[0][0])


from contextlib import contextmanager

@contextmanager
def _fake_read(conn):
    yield conn
