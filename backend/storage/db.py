"""Database entry point for PostgreSQL runtime and explicit legacy recovery.

Runtime never falls back to SQLite after a PostgreSQL error. Historical schema,
imports and upgrades are isolated from native transaction and repository code.
"""
from __future__ import annotations
import os
import sqlite3
import threading
import time
import sys
from contextlib import contextmanager
from pathlib import Path
from backend.database.legacy_schema import _SCHEMA_SQL
from backend.database.legacy_upgrades import _LIVE_BOARD_SCHEMA_VERSION, _migrate_bot_feedback_columns
from backend.database.repositories.case_writes import extract_case_columns as _extract_case_columns

_INIT_LOCK = threading.RLock()
_INITIALIZED_DBS: set[str] = set()

def get_data_dir(override: Path | str | None = None) -> Path:
    if override is not None:
        p = Path(override)
    else:
        p = Path(os.getenv("DATA_DIR", "/app/data"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_path_for(data_dir: Path | str | None = None) -> Path:
    return get_data_dir(data_dir) / "kurtex.sqlite3"


def _open_connection(db_path: Path) -> sqlite3.Connection:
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


def _migrate_legacy_json(conn, data_dir):
    from backend.database.legacy_import import _migrate_legacy_json as migrate
    return migrate(conn, data_dir, bump_version=bump_version)


def _migrate_live_board_schema(conn):
    from backend.database.legacy_upgrades import _migrate_live_board_schema as migrate
    return migrate(conn, sync_normalized_case_row=sync_normalized_case_row, bump_version=bump_version)


def _migrate_proofs_to_invoices(conn):
    from backend.database.legacy_upgrades import _migrate_proofs_to_invoices as migrate
    return migrate(conn, bump_version=bump_version)


def sync_normalized_case_row(conn, case):
    if getattr(conn, "postgres", False):
        from backend.database.repositories.case_writes import sync_normalized_case_row as sync
        return sync(conn.raw, case)
    from backend.database.legacy_case_writes import sync_normalized_case_row as sync
    return sync(conn, case)


def append_case_event(conn, case_id, event_type, actor_id="", actor_name="", summary=None, created_at=""):
    if getattr(conn, "postgres", False):
        from backend.database.repositories.case_writes import append_case_event as append
        return append(conn.raw, case_id, event_type, actor_id, actor_name, summary, created_at)
    from backend.database.legacy_case_writes import append_case_event as append
    return append(conn, case_id, event_type, actor_id, actor_name, summary, created_at)


def get_latest_event_cursor(data_dir=None):
    from backend.database.repositories.events import get_latest_event_cursor as get
    return get(data_dir, db=sys.modules[__name__])


def get_events_since(cursor, limit=120, data_dir=None):
    from backend.database.repositories.events import get_events_since as get
    return get(cursor, limit, data_dir, db=sys.modules[__name__])


def _ensure_ready(data_dir: Path | str | None = None) -> tuple[sqlite3.Connection, Path]:
    d = get_data_dir(data_dir)
    db_path = d / "kurtex.sqlite3"
    marker = d / ".kurtex-db-initialized"
    resolved = str(db_path.resolve())
    if not db_path.exists() and marker.exists():
        raise FileNotFoundError(
            f"Previously initialized database {db_path} is missing; refusing to recreate empty storage."
        )
    conn = _open_connection(db_path)
    if resolved not in _INITIALIZED_DBS or not marker.exists():
        with _INIT_LOCK:
            if resolved not in _INITIALIZED_DBS or not marker.exists():
                if db_path.exists() and marker.exists():
                    try:
                        meta_rows = {
                            r["key"]: r["value"]
                            for r in conn.execute(
                                "SELECT key, value FROM meta WHERE key IN ('live_board_normalized_v1','live_board_schema_version')"
                            ).fetchall()
                        }
                        if (
                            meta_rows.get("live_board_normalized_v1") == "1"
                            and meta_rows.get("live_board_schema_version") == _LIVE_BOARD_SCHEMA_VERSION
                        ):
                            _INITIALIZED_DBS.add(resolved)
                            return conn, d
                    except sqlite3.Error:
                        pass
                for attempt in range(8):
                    try:
                        conn.execute("PRAGMA journal_mode=WAL")
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            for stmt in _SCHEMA_SQL.split(";"):
                                sql = stmt.strip()
                                if sql:
                                    conn.execute(sql)
                            _migrate_bot_feedback_columns(conn)
                            _migrate_legacy_json(conn, d)
                            _migrate_live_board_schema(conn)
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


def postgres_enabled() -> bool:
    return os.getenv("KURTEX_CORE_STORAGE") == "postgres"


@contextmanager
def read_conn(data_dir: Path | str | None = None):
    if postgres_enabled():
        from backend.storage.postgres_core import connect
        with connect() as conn:
            yield conn
        return
    conn, _ = _ensure_ready(data_dir)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_tx(data_dir: Path | str | None = None, *, case_id=None):
    if postgres_enabled():
        from backend.storage.postgres_core import connect
        with connect(write=True, scope=f"case:{case_id}" if case_id is not None else None) as conn:
            yield conn
        return
    conn, _ = _ensure_ready(data_dir)
    try:
        for attempt in range(8):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() and attempt < 7:
                    time.sleep(0.02 * (attempt + 1))
                    continue
                raise
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


def bump_version(conn: sqlite3.Connection, key: str) -> int:
    if getattr(conn, "postgres", False):
        row = conn.raw.execute(
            """INSERT INTO meta(key,value) VALUES (%s,'1')
               ON CONFLICT(key) DO UPDATE SET value=(meta.value::bigint+1)::text
               RETURNING value""", (key,),
        ).fetchone()
        return int(row[0])
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    next_val = (int(row["value"]) if row else 0) + 1
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(next_val)),
    )
    return next_val


def get_version(key: str, data_dir: Path | str | None = None) -> int:
    from backend.database.repositories.events import get_version as get
    return get(key, data_dir, db=sys.modules[__name__])


def reset_init_cache() -> None:
    with _INIT_LOCK:
        _INITIALIZED_DBS.clear()
    close_all_connections()
