"""Durable AI knowledge documents; legacy JSON is import-only, never rewritten."""
from contextlib import contextmanager
import json

from backend.storage.document_state import DocumentState


class KnowledgeDocuments:
    def __init__(self, data_dir, legacy_path, index, logger, lock):
        self.state = DocumentState(data_dir, "ai-maintenance-knowledge", legacy_path, list)
        self.index = index
        self.logger = logger
        self.lock = lock

    def read(self):
        # Fail closed on corrupt source/state rather than returning an empty catalog.
        return self.state.read()

    @contextmanager
    def edit(self):
        # The database transaction protects read-modify-write across processes.
        # The process lock serializes the derived index refresh within a worker.
        with self.lock:
            with self.state.edit() as items:
                before = json.dumps(items, ensure_ascii=False, allow_nan=False)
                yield items
                changed = json.dumps(items, ensure_ascii=False, allow_nan=False) != before
            if changed:
                try:
                    self.index.sync(self.state.read())
                except Exception:
                    self.logger.exception("Knowledge index sync failed; will retry on retrieval")
