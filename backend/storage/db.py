"""Shared SQLite (WAL mode) persistence engine for Kurtex Bot & API.

Replaces full-file JSON rewrites and cross-process fcntl file locks with indexed
ACID transactions on DATA_DIR/kurtex.sqlite3, while automatically performing a
lossless one-time import of any legacy JSON files present on the volume.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator
from backend.storage.db_schema import (  # noqa: F401
    _LIVE_BOARD_SCHEMA_VERSION, _SCHEMA_SQL, _extract_case_columns, _migrate_bot_feedback_columns,
    _migrate_legacy_json, _migrate_live_board_schema, _upgrade_feedback_only, bump_version, sync_normalized_case_row,
)

logger = logging.getLogger(__name__)

_INIT_LOCK = threading.RLock()
_INITIALIZED_DBS: set[str] = set()
_THREAD_LOCAL = threading.local()
_ALL_CONNS_LOCK = threading.Lock()
_ALL_CONNS: set[sqlite3.Connection] = set()


def get_data_dir(override: Path | str | None = None) -> Path:
    if override is not None:
        p = Path(override)
    else:
        p = Path(os.getenv("DATA_DIR", "/app/data"))
    if not chosen_database():  # PostgreSQL needs no folder
        p.mkdir(parents=True, exist_ok=True)
    return p


def db_path_for(data_dir: Path | str | None = None) -> Path:
    return get_data_dir(data_dir) / "kurtex.sqlite3"


def _open_connection(db_path: Path) -> sqlite3.Connection:
    from backend.storage.runtime_engine import require_supported_storage
    require_supported_storage()
    conn = sqlite3.connect(
        str(db_path),
        timeout=20.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    return conn


def close_thread_connections() -> None:
    return None


def close_all_connections() -> None:
    import gc
    gc.collect()
    return None


def append_case_event(
    conn: sqlite3.Connection,
    case_id: str,
    event_type: str,
    actor_id: str = "",
    actor_name: str = "",
    summary: dict | None = None,
    created_at: str = "",
) -> int:
    """Append an immutable event to the delta stream and return the new cursor ID."""
    cur = conn.execute(
        """INSERT INTO case_events(case_id, event_type, actor_id, actor_name, summary_json, created_at)
           VALUES(?,?,?,?,?,?)""",
        (
            str(case_id or ""),
            str(event_type or "updated"),
            str(actor_id or ""),
            str(actor_name or ""),
            json.dumps(summary or {}, separators=(",", ":"), default=str),
            str(created_at or ""),
        ),
    )
    return int(cur.lastrowid or 0)


def get_latest_event_cursor(data_dir: Path | str | None = None) -> int:
    with read_conn(data_dir) as conn:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM case_events").fetchone()
        return int(row["max_id"]) if row else 0


def get_events_since(cursor: int, limit: int = 120, data_dir: Path | str | None = None) -> list[dict]:
    with read_conn(data_dir) as conn:
        rows = conn.execute(
            """SELECT id, case_id, event_type, actor_id, actor_name, summary_json, created_at
               FROM case_events
               WHERE id > ?
               ORDER BY id ASC
               LIMIT ?""",
            (max(0, int(cursor)), max(1, min(int(limit), 500))),
        ).fetchall()
    result = []
    for r in rows:
        try:
            summary = json.loads(r["summary_json"])
        except Exception:
            summary = {}
        result.append({
            "cursor": int(r["id"]),
            "case_id": r["case_id"],
            "event_type": r["event_type"],
            "actor_id": r["actor_id"],
            "actor_name": r["actor_name"],
            "summary": summary,
            "created_at": r["created_at"],
        })
    return result


def _ensure_schema(data_dir: Path | str | None = None, *, force_migrations: bool = False) -> tuple[sqlite3.Connection, Path]:
    d = get_data_dir(data_dir)
    db_path = d / "kurtex.sqlite3"
    marker = d / ".kurtex-db-initialized"
    resolved = str(db_path.resolve())
    if not db_path.exists() and marker.exists():
        raise FileNotFoundError(
            f"Previously initialized database {db_path} is missing; refusing to recreate empty storage."
        )
    conn = _open_connection(db_path)
    if force_migrations or resolved not in _INITIALIZED_DBS or not marker.exists():
        with _INIT_LOCK:
            if force_migrations or resolved not in _INITIALIZED_DBS or not marker.exists():
                if not force_migrations and db_path.exists() and marker.exists():
                    try:
                        meta_rows = {
                            r["key"]: r["value"]
                            for r in conn.execute(
                                "SELECT key, value FROM meta WHERE key IN ('live_board_normalized_v1','live_board_schema_version')"
                            ).fetchall()
                        }
                        legacy_exp_trigs = conn.execute(
                            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name IN ('expense_shape_insert','expense_shape_update')"
                        ).fetchall()
                        has_legacy_exp_trig = any(row[0] and "'Road service'" in row[0] for row in legacy_exp_trigs)
                        if (
                            not has_legacy_exp_trig
                            and meta_rows.get("live_board_normalized_v1") == "1"
                            and meta_rows.get("live_board_schema_version") == _LIVE_BOARD_SCHEMA_VERSION
                        ):
                            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dashboard_release_plans'").fetchone():
                                _upgrade_feedback_only(conn)
                            _INITIALIZED_DBS.add(resolved)
                            return conn, d
                    except sqlite3.Error:
                        pass
                for attempt in range(8):
                    try:
                        conn.execute("PRAGMA journal_mode=WAL")
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            from backend.storage import migration_guard as guard
                            before = guard.capture(conn)
                            fk_before = set(tuple(r) for r in conn.execute("PRAGMA foreign_key_check"))
                            for stmt in _SCHEMA_SQL.split(";"):
                                sql = stmt.strip()
                                if sql:
                                    conn.execute(sql)
                            _migrate_bot_feedback_columns(conn)
                            _migrate_legacy_json(conn, d)
                            _migrate_live_board_schema(conn)
                            legacy_exp_trigs = conn.execute(
                                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name IN ('expense_shape_insert','expense_shape_update')"
                            ).fetchall()
                            if any(row[0] and "'Road service'" in row[0] for row in legacy_exp_trigs):
                                from backend.storage import backup_ops as _backup_ops
                                _backup_ops.install_expense_constraints(conn)
                            guard.check_integrity(conn)
                            if not set(tuple(r) for r in conn.execute("PRAGMA foreign_key_check")) <= fk_before:
                                raise guard.MigrationSafetyError("Migration introduced foreign key violations")
                            guard.validate(before, guard.capture(conn))
                            conn.execute("COMMIT")
                        except BaseException:
                            try:
                                conn.execute("ROLLBACK")
                            except sqlite3.Error:
                                pass
                            raise
                        if not marker.exists():
                            try:
                                marker.touch(mode=0o600)
                            except OSError:
                                marker.touch()
                        _INITIALIZED_DBS.add(resolved)
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" in str(exc).lower() and attempt < 7:
                            time.sleep(0.05 * (attempt + 1))
                            continue
                        conn.close()
                        raise
    return conn, d


_TAG_INSTALL_ATTEMPTS = set()


def _ensure_ready(data_dir=None, *, force_migrations=False):
    from backend.storage import unit_tags
    conn, d = _ensure_schema(data_dir, force_migrations=force_migrations)
    with _INIT_LOCK:
        if d not in _TAG_INSTALL_ATTEMPTS or force_migrations:
            try:
                unit_tags.install(conn, d / "kurtex.sqlite3")
            except (OSError, sqlite3.Error, ValueError):
                logger.exception("Unit index deferred. Reading original unit numbers.")
            _TAG_INSTALL_ATTEMPTS.add(d)
    if not force_migrations and not os.environ.get("PYTEST_CURRENT_TEST"):
        from backend.storage import case_versions
        try:
            case_versions.schedule(d / "kurtex.sqlite3")
        except (OSError, RuntimeError):
            logger.warning("Case consistency check could not start", exc_info=True)
    return conn, d


_process_database = None
_chosen_database = ContextVar("chosen_database", default=None)


def use_database(database) -> None:
    """The PostgreSQL application calls this once at startup. Without it the stores use the SQLite file."""
    global _process_database
    _process_database = database


@contextmanager
def using_database(database):
    """The same for one block of work, for example one request."""
    token = _chosen_database.set(database)
    try:
        yield
    finally:
        _chosen_database.reset(token)


def chosen_database():
    return _chosen_database.get() or _process_database


def cache_scope(data_dir) -> str:
    """What a cache in memory belongs to: the folder of the SQLite file, or the PostgreSQL import."""
    database = chosen_database()
    return database.name if database else str(Path(data_dir).resolve())


def has_table(conn, name: str) -> bool:
    if not isinstance(conn, sqlite3.Connection):
        return conn.has_table(name)
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


@contextmanager
def read_conn(data_dir: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    database = chosen_database()
    if database:
        with database.read_conn() as conn:
            yield conn
        return
    from backend.core import ops_metrics
    started=time.monotonic()
    conn, _ = _ensure_ready(data_dir)
    try:
        yield conn
    finally:
        conn.close()
        ops_metrics.db_sample("read",time.monotonic()-started)


@contextmanager
def write_tx(data_dir: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    database = chosen_database()
    if database:
        with database.write_tx() as conn:
            yield conn
        return
    from backend.core import ops_metrics
    started=time.monotonic()
    conn, _ = _ensure_ready(data_dir)
    try:
        for attempt in range(8):
            try:
                conn.execute("BEGIN IMMEDIATE")
                ops_metrics.db_sample("wait",time.monotonic()-started)
                break
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    ops_metrics.db_sample("lock",time.monotonic()-started,locked=True)
                    if attempt < 7:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                raise
        try:
            yield conn
            if conn.execute("SELECT 1 FROM meta WHERE key='unit_tags_v1'").fetchone():
                from backend.storage import unit_tags
                unit_tags.flush(conn)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
        ops_metrics.db_sample("write",time.monotonic()-started)


def get_version(key: str, data_dir: Path | str | None = None) -> int:
    with read_conn(data_dir) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return int(row["value"]) if row else 0


def reset_init_cache() -> None:
    with _INIT_LOCK:
        _INITIALIZED_DBS.clear()
    _TAG_INSTALL_ATTEMPTS.clear()
    close_all_connections()
