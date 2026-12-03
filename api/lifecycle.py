"""lifecycle: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
import logging
import os
import time
from pathlib import Path
from threading import Thread
from threading import Lock
from backend.storage import db as kurtex_db


def register_lifecycle(*,
    app,
    logger,
    data_dir,
    chat_storage,
    learning_storage,
    fleet_knowledge_storage,
    is_testing,
    API_PORT,
    RUNTIME_SETTINGS,
    case_snapshot,
):
    _api_worker_lock = Lock()
    _api_worker_proc = None
    _api_stopping = False


    def stop_api_server():
        nonlocal _api_worker_proc, _api_stopping
        _api_stopping = True
        with _api_worker_lock:
            proc = _api_worker_proc
            _api_worker_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


    def _learning_sync_worker():
        from threading import Event
        try:
            for owner, chats in chat_storage().all_chats():
                for chat in chats:
                    learning_storage().capture_chat(owner, chat)
        except Exception:
            logger.exception("Initial chat-learning import failed")
        signature = None
        while not _api_stopping:
            try:
                current = kurtex_db.get_version("cases_version", data_dir())
                if current != signature:
                    cases, stale = case_snapshot.read(data_dir() / "cases.json")
                    if not stale:
                        fleet_knowledge_storage().ingest_cases([c for c in cases if not is_testing(c)])
                        signature = current
            except Exception:
                logger.exception("Case-learning sync failed")
            Event().wait(60)


    def run_api_server():
        """Run a threaded production WSGI worker alongside Telegram polling."""
        nonlocal _api_worker_proc, _api_stopping
        import atexit
        atexit.register(stop_api_server)
        _api_stopping = False
        Thread(target=_learning_sync_worker, daemon=True, name="maintenance-learning-sync").start()
        if os.getenv("KURTEX_API_SERVER", "gunicorn").lower() == "werkzeug":
            logging.getLogger("werkzeug").setLevel(logging.ERROR)
            app.run(host="0.0.0.0", port=API_PORT, debug=False, use_reloader=False, threaded=True)
            return
        import subprocess, sys
        command = RUNTIME_SETTINGS.gunicorn_command()
        while not _api_stopping:
            try:
                with _api_worker_lock:
                    if _api_stopping:
                        break
                    worker = subprocess.Popen(command, cwd=str(Path(__file__).resolve().parents[1]))
                    _api_worker_proc = worker
                status = worker.wait()
                with _api_worker_lock:
                    if _api_worker_proc is worker:
                        _api_worker_proc = None
                if _api_stopping:
                    break
                logger.error("Kurtex API worker exited (%s); restarting shortly.", status)
            except OSError:
                logger.exception("Unable to launch Kurtex API worker")
            if not _api_stopping:
                time.sleep(3)


    def start_api_thread():
        Thread(target=run_api_server, daemon=True, name="kurtex-api").start()
        logger.info("Kurtex API started on port %s", API_PORT)



    # в”Ђв”Ђ Operations intelligence: recurring issues, similarity, knowledge в”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђв”Ђ

    return (
        stop_api_server,
        _learning_sync_worker,
        run_api_server,
        start_api_thread,
    )
