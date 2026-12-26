"""One in-app notification for one person. The same unread message is not repeated."""
import json
import logging
import uuid
from datetime import datetime

from backend.storage import db

logger = logging.getLogger(__name__)


def notify(user, kind, title, message, severity="info", *, data_dir=None):
    try:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with db.write_tx(data_dir) as conn:
            recent = conn.execute("SELECT data_json FROM notifications WHERE user_key=? ORDER BY created_at DESC LIMIT 30", (user,)).fetchall()
            for row in recent:
                known = json.loads(row["data_json"])
                if known.get("title") == title and known.get("message") == message and not known.get("seen"):
                    return
            item = {"id": uuid.uuid4().hex, "user": user, "kind": kind, "title": title, "message": message,
                    "severity": severity, "seen": False, "created_at": now}
            conn.execute("INSERT INTO notifications(id, user_key, created_at, seen, data_json) VALUES(?,?,?,?,?)",
                         (item["id"], user, now, 0, json.dumps(item, ensure_ascii=False, separators=(",", ":"))))
    except Exception as exc:
        logger.warning("Notification write failed: %s", exc)
