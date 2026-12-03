"""Independent API, Telegram and learning processes on the existing volume.

The Railway service owns one supervisor; Gunicorn does not depend on Telegram
startup or polling. Bounded restarts prevent a broken child from spinning.
"""
from __future__ import annotations
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from threading import Event

from api.runtime import RuntimeSettings

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Child:
    name: str
    command: list[str]
    process: subprocess.Popen | None = None
    started: float = 0.0
    restart_at: float = 0.0
    failures: int = 0


def children(settings):
    return [
        Child("api", settings.gunicorn_command()),
        Child("telegram", [sys.executable, "-m", "bot"]),
        Child("learning", [sys.executable, "-m", "backend.ai.sync_worker"]),
    ]


def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def supervise(settings):
    stop = Event()
    def request_stop(_sig, _frame):
        stop.set()
    previous = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    processes = children(settings)
    env = dict(os.environ, KURTEX_API_EXTERNAL="1", PYTHONUNBUFFERED="1")
    try:
        while not stop.is_set():
            now = time.monotonic()
            for child in processes:
                if stop.is_set():
                    break
                if child.process is not None:
                    status = child.process.poll()
                    if status is None:
                        continue
                    # Remove any remaining descendants before starting a replacement.
                    _signal_group(child.process, signal.SIGTERM)
                    child.process = None
                    child.failures = 0 if now - child.started >= 300 else child.failures
                    child.failures += 1
                    logger.error("Runtime child %s exited status=%s failures=%s",
                                 child.name, status, child.failures)
                    if child.failures > 5:
                        raise RuntimeError(f"Runtime child restart budget exhausted: {child.name}")
                    child.restart_at = now + min(30, 2 ** child.failures)
                if now < child.restart_at:
                    continue
                child.process = subprocess.Popen(child.command, cwd=ROOT, env=env,
                                                 start_new_session=True)
                child.started = time.monotonic()
                logger.info("Runtime child started: %s pid=%s", child.name, child.process.pid)
            stop.wait(0.5)
    finally:
        active = [child.process for child in processes if child.process is not None]
        for proc in active:
            _signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + settings.graceful_timeout
        for proc in active:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _signal_group(proc, signal.SIGKILL)
                proc.wait(timeout=5)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main():
    logging.basicConfig(level=logging.INFO)
    supervise(RuntimeSettings.from_env())


if __name__ == "__main__":
    main()
