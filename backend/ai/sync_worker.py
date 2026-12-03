"""Maintenance learning worker, independent from HTTP and Telegram."""
import logging
import signal
from threading import Event

from api.runtime import RuntimeSettings, install_postgres_guard
from backend.database.repositories.ai_chats import ChatStore
from backend.database.repositories.ai_learning import LearningStore
from backend.database.repositories.fleet_knowledge import FleetKnowledgeStore
from backend.core.case_snapshot import CaseSnapshot
from backend.domains.case_formatting import is_testing
from backend.storage import db

logger = logging.getLogger(__name__)


def run(settings, stop):
    install_postgres_guard(settings)
    data_dir = settings.data_dir
    chats = ChatStore(data_dir)
    learning = LearningStore(data_dir / "ai_learning.sqlite3")
    knowledge = FleetKnowledgeStore(data_dir / "fleet_knowledge.sqlite3")
    snapshot = CaseSnapshot()
    imported = False
    version = None
    while not stop.is_set():
        try:
            if not imported:
                for owner, records in chats.all_chats():
                    for chat in records:
                        if stop.is_set():
                            return
                        learning.capture_chat(owner, chat)
                imported = True
            current = db.get_version("cases_version", data_dir)
            if current != version:
                cases, stale = snapshot.read(data_dir / "cases.json")
                if not stale:
                    knowledge.ingest_cases([c for c in cases if not is_testing(c)])
                    version = current
        except Exception:
            logger.exception("Maintenance learning sync failed")
        stop.wait(60)


def main():
    logging.basicConfig(level=logging.INFO)
    stop = Event()
    def request_stop(_sig, _frame):
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request_stop)
    run(RuntimeSettings.from_env(), stop)


if __name__ == "__main__":
    main()
