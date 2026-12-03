"""Notification use cases: audience filtering and duplicate suppression."""
from datetime import datetime
import uuid


class NotificationService:
    def __init__(self, repository, logger):
        self.repository = repository
        self.logger = logger

    def read_recent(self):
        try:
            return self.repository.all_recent()
        except Exception as exc:
            self.logger.warning("Notification read failed: %s", type(exc).__name__)
            return []

    def replace_all(self, items):
        self.repository.replace_all(items)

    def notify(self, key, kind, title, message, severity="info"):
        try:
            item = {"id": uuid.uuid4().hex, "user": key, "kind": kind, "title": title,
                    "message": message, "severity": severity, "seen": False,
                    "created_at": datetime.now().astimezone().isoformat(timespec="seconds")}
            self.repository.insert_unless_duplicate(item)
        except Exception as exc:
            self.logger.warning("Notification write failed: %s", type(exc).__name__)

    def inbox(self, key, trainer):
        items = self.repository.inbox(key)
        if not trainer:
            items = [n for n in items if n.get("kind") not in ("ai", "system", "developer")]
        return {"items": items[:100], "unseen": sum(1 for n in items if not n.get("seen"))}

    def delete(self, key, nid=None):
        return self.repository.delete(key, nid)

    def mark_seen(self, key, nid=None):
        self.repository.mark_seen(key, nid)
