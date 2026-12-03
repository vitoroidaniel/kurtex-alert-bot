"""Notification persistence using the existing shared transaction provider.

The provider currently preserves the legacy query contract over PostgreSQL.
Keep the write lock until all core writers are converted to native locking.
"""
import json


def _encode(item):
    return json.dumps(item, ensure_ascii=False, separators=(",", ":"))


class NotificationRepository:
    def __init__(self, db, data_dir):
        self.db = db
        self.data_dir = data_dir

    def all_recent(self):
        with self.db.read_conn(self.data_dir) as conn:
            rows = conn.execute("SELECT data_json FROM notifications ORDER BY created_at DESC LIMIT 1000").fetchall()
        return [json.loads(r["data_json"]) for r in rows]

    def replace_all(self, items):
        # Legacy compatibility only. Not used by normal request handlers.
        with self.db.write_tx(self.data_dir) as conn:
            conn.execute("DELETE FROM notifications")
            for item in list(items)[-1000:]:
                if isinstance(item, dict) and item.get("id"):
                    self._insert(conn, str(item["id"]), str(item.get("user") or "user"),
                                 str(item.get("created_at") or ""), item)

    @staticmethod
    def _insert(conn, ident, user_key, created, item):
        conn.execute(
            "INSERT INTO notifications(id, user_key, created_at, seen, data_json) VALUES(?,?,?,?,?)",
            (ident, user_key, created, int(bool(item.get("seen"))), _encode(item)),
        )

    def insert_unless_duplicate(self, item):
        key = item["user"]
        with self.db.write_tx(self.data_dir) as conn:
            rows = conn.execute(
                "SELECT data_json FROM notifications WHERE user_key=? ORDER BY created_at DESC LIMIT 30",
                (key,),
            ).fetchall()
            for row in rows:
                old = json.loads(row["data_json"])
                if old.get("title") == item["title"] and old.get("message") == item["message"] and not old.get("seen"):
                    return False
            self._insert(conn, item["id"], key, item["created_at"], item)
            return True

    def inbox(self, key):
        with self.db.read_conn(self.data_dir) as conn:
            rows = conn.execute(
                "SELECT data_json FROM notifications WHERE user_key=? ORDER BY created_at DESC LIMIT 200",
                (key,),
            ).fetchall()
        return [json.loads(r["data_json"]) for r in rows]

    def delete(self, key, nid=None):
        with self.db.write_tx(self.data_dir) as conn:
            if nid is None:
                return conn.execute("DELETE FROM notifications WHERE user_key=?", (key,)).rowcount
            return conn.execute("DELETE FROM notifications WHERE id=? AND user_key=?", (nid, key)).rowcount

    def mark_seen(self, key, nid=None):
        with self.db.write_tx(self.data_dir) as conn:
            if nid is None:
                rows = conn.execute("SELECT id,data_json FROM notifications WHERE user_key=? AND seen=0", (key,)).fetchall()
            else:
                rows = conn.execute("SELECT id,data_json FROM notifications WHERE id=? AND user_key=?", (nid, key)).fetchall()
            for row in rows:
                item = json.loads(row["data_json"])
                item["seen"] = True
                conn.execute("UPDATE notifications SET seen=1, data_json=? WHERE id=? AND user_key=?",
                             (_encode(item), row["id"], key))
