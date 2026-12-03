"""Case and alert operations with a native PostgreSQL persistence path."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from backend.core.app_time import (
    chicago_date_str,
    parse_timestamp,
    today_str,
    utc_now,
    week_start_str,
)
from backend.core.test_case_rules import TEST_LANE_STAGE, should_auto_move_to_test_lane
from backend.storage import db
from backend.database.repositories.cases import CaseReadRepository

logger = logging.getLogger(__name__)

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

CASES_FILE = DATA_DIR / "cases.json"
ALERTS_FILE = DATA_DIR / "active_alerts.json"
_READ_CACHE: dict[Path, tuple[tuple[int, int, int], object, bool]] = {}


def _storage_dir() -> Path:
    """Resolve active storage directory, honoring test overrides on CASES_FILE or DATA_DIR."""
    default_cases = Path(os.getenv("DATA_DIR", "/app/data")) / "cases.json"
    if CASES_FILE != default_cases and CASES_FILE.parent != DATA_DIR:
        CASES_FILE.parent.mkdir(parents=True, exist_ok=True)
        return CASES_FILE.parent
    env_dir = Path(os.getenv("DATA_DIR", "/app/data"))
    if env_dir != DATA_DIR:
        env_dir.mkdir(parents=True, exist_ok=True)
        return env_dir
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def _upsert_case_row(
    conn: sqlite3.Connection,
    case: dict,
    *,
    event_type: str = "updated",
    actor_id: str = "",
    actor_name: str = "",
) -> None:
    if getattr(conn, "postgres", False):
        from backend.database.repositories.case_writes import persist_case
        return persist_case(conn.raw, case, event_type=event_type, actor_id=actor_id, actor_name=actor_name)
    cols = db._extract_case_columns(case)
    conn.execute(
        """INSERT INTO cases(
            id, status, agent_id, opened_at, assigned_at, reported_at,
            closed_at, updated_at, report_msg_id, unit_number,
            driver_name, group_name, source, workspace_request_id,
            created_by_id, data_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
            status=excluded.status,
            agent_id=excluded.agent_id,
            opened_at=excluded.opened_at,
            assigned_at=excluded.assigned_at,
            reported_at=excluded.reported_at,
            closed_at=excluded.closed_at,
            updated_at=excluded.updated_at,
            report_msg_id=excluded.report_msg_id,
            unit_number=excluded.unit_number,
            driver_name=excluded.driver_name,
            group_name=excluded.group_name,
            source=excluded.source,
            workspace_request_id=excluded.workspace_request_id,
            created_by_id=excluded.created_by_id,
            data_json=excluded.data_json""",
        cols,
    )
    db.sync_normalized_case_row(conn, case)
    db.append_case_event(
        conn,
        str(case.get("id") or ""),
        event_type,
        actor_id=actor_id,
        actor_name=actor_name,
        summary={
            "status": str(case.get("status") or ""),
            "agent_id": case.get("agent_id"),
            "board_stage": str(case.get("board_stage") or ""),
            "board_rank": float(case.get("board_rank") or 0.0),
            "priority": str(case.get("priority") or "normal"),
            "unit_number": str(case.get("unit_number") or ""),
        },
        created_at=str(case.get("updated_at") or case.get("opened_at") or ""),
    )
    db.bump_version(conn, "cases_version")


def _load(path: Path, *, strict: bool = False) -> list[dict]:
    if path == CASES_FILE:
        sdir = _storage_dir()
        try:
            with db.read_conn(sdir) as conn:
                rows = conn.execute("SELECT data_json FROM cases ORDER BY rowid ASC").fetchall()
                return [json.loads(r["data_json"]) for r in rows]
        except Exception as exc:
            logger.error("Failed to load cases from SQLite: %s", exc)
            if strict or path == CASES_FILE:
                raise
            return []
    if not path.exists():
        return []
    try:
        stat = path.stat()
        signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        cached = _READ_CACHE.get(path)
        if cached is None or cached[0] != signature:
            value = json.loads(path.read_text(encoding="utf-8"))
            flat = isinstance(value, list) and all(
                isinstance(row, dict) and all(not isinstance(v, (list, dict)) for v in row.values())
                for row in value
            )
            _READ_CACHE[path] = (signature, value, flat)
        cached = _READ_CACHE[path]
        return [dict(row) for row in cached[1]] if cached[2] else copy.deepcopy(cached[1])
    except Exception as exc:
        logger.error("Failed to load %s: %s", path.name, exc)
        if strict:
            raise
        return []


def _save(path: Path, data: list[dict] | dict, *, strict: bool = False) -> None:
    if path == CASES_FILE:
        if not isinstance(data, list):
            raise ValueError("Case storage requires a list of case objects.")
        sdir = _storage_dir()
        with db.write_tx(sdir) as conn:
            conn.execute("DELETE FROM cases")
            for case in data:
                if isinstance(case, dict) and case.get("id"):
                    conn.execute(
                        """INSERT INTO cases(
                            id, status, agent_id, opened_at, assigned_at, reported_at,
                            closed_at, updated_at, report_msg_id, unit_number,
                            driver_name, group_name, source, workspace_request_id,
                            created_by_id, data_json
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        db._extract_case_columns(case),
                    )
            db.bump_version(conn, "cases_version")
        return

    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        payload = json.dumps(data, separators=(",", ":"), default=str)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
        _READ_CACHE.pop(path, None)
    except Exception as exc:
        logger.error("Failed to save %s: %s", path.name, exc)
        if strict:
            raise
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def now_iso() -> str:
    return utc_now().isoformat()


def get_cases_version() -> int:
    return db.get_version("cases_version", _storage_dir())


# ── Cases — write ─────────────────────────────────────────────────────────────

def is_maintenance_report(case: dict) -> bool:
    return bool(
        case.get("status") == "reported"
        or case.get("report_data")
        or (case.get("unit_number") and case.get("issue_text"))
    )


def workspace_revision(case: dict) -> str:
    import hashlib
    from backend.core.case_snapshot import normalize
    return hashlib.sha256(json.dumps(normalize(case), sort_keys=True, default=str).encode()).hexdigest()


def mark_missed(case_id: str) -> None:
    with db.write_tx(_storage_dir(), case_id=case_id) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return
        case = json.loads(row["data_json"])
        if case.get("status") == "open" and case.get("agent_id") is None:
            case["status"] = "missed"
            case["updated_at"] = now_iso()
            _upsert_case_row(conn, case)


def set_report_msg_id(case_id: str, msg_id: int) -> None:
    with db.write_tx(_storage_dir(), case_id=case_id) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return
        case = json.loads(row["data_json"])
        case["report_msg_id"] = msg_id
        _upsert_case_row(conn, case)


# ── Cases — indexed reads ─────────────────────────────────────────────────────

# Public compatibility names delegate to the native read repository.
_case_reads = CaseReadRepository(db, lambda: _storage_dir(), is_maintenance_report)
get_case = _case_reads.get_case
get_cases_by_ids = _case_reads.get_cases_by_ids
get_cases_for_agent_today = _case_reads.get_cases_for_agent_today
get_all_cases_for_agent = _case_reads.get_all_cases_for_agent
get_active_cases_for_agent = _case_reads.get_active_cases_for_agent
count_active_cases_for_agent = _case_reads.count_active_cases_for_agent
get_agent_cases_page_data = _case_reads.get_agent_cases_page_data
get_case_or_prefix = _case_reads.get_case_or_prefix
get_active_case_for_agent = _case_reads.get_active_case_for_agent
get_cases_today = _case_reads.get_cases_today
get_cases_between = _case_reads.get_cases_between
get_cases_this_week = _case_reads.get_cases_this_week
get_all_cases = _case_reads.get_all_cases
get_workspace_board_cases = _case_reads.get_workspace_board_cases
get_untouched_unassigned_cases = _case_reads.get_untouched_unassigned_cases

async def async_get_active_case_for_agent(agent_id):
    return await asyncio.to_thread(get_active_case_for_agent, agent_id)

async def async_get_active_cases_for_agent(agent_id, status_filter=None, limit=None, offset=0):
    return await asyncio.to_thread(get_active_cases_for_agent, agent_id, status_filter, limit, offset)

async def async_count_active_cases_for_agent(agent_id):
    return await asyncio.to_thread(count_active_cases_for_agent, agent_id)

async def async_get_agent_cases_page_data(agent_id, status_filter=None, page=0, per_page=5):
    return await asyncio.to_thread(get_agent_cases_page_data, agent_id, status_filter, page, per_page)

async def async_create_case(case_id, driver_name, driver_username, group_name, description):
    return await asyncio.to_thread(
        create_case, case_id, driver_name, driver_username, group_name, description
    )

async def async_assign_case(case_id, agent_id, agent_name, agent_username, allow_reassign=False):
    return await asyncio.to_thread(
        assign_case, case_id, agent_id, agent_name, agent_username, allow_reassign
    )

async def async_save_maintenance_report(case_id, data, report_text, media):
    return await asyncio.to_thread(save_maintenance_report, case_id, data, report_text, media)

async def async_close_case(
    case_id,
    notes=None,
    *,
    replaced_parts=None,
    parts_replaced=None,
    closed_by_id=None,
    closed_by_name=None,
):
    return await asyncio.to_thread(
        close_case,
        case_id,
        notes,
        replaced_parts=replaced_parts,
        parts_replaced=parts_replaced,
        closed_by_id=closed_by_id,
        closed_by_name=closed_by_name,
    )


async def async_mark_missed(case_id):
    return await asyncio.to_thread(mark_missed, case_id)

async def async_get_case(case_id):
    return await asyncio.to_thread(get_case, case_id)

async def async_get_cases_for_agent_today(agent_id):
    return await asyncio.to_thread(get_cases_for_agent_today, agent_id)

async def async_get_all_cases_for_agent(agent_id):
    return await asyncio.to_thread(get_all_cases_for_agent, agent_id)

async def async_get_cases_today():
    return await asyncio.to_thread(get_cases_today)

async def async_get_cases_between(start, end):
    return await asyncio.to_thread(get_cases_between, start, end)

async def async_get_cases_this_week():
    return await asyncio.to_thread(get_cases_this_week)

async def async_get_untouched_unassigned_cases():
    return await asyncio.to_thread(get_untouched_unassigned_cases)

async def async_set_report_msg_id(case_id, msg_id):
    return await asyncio.to_thread(set_report_msg_id, case_id, msg_id)

async def async_upsert_active_alert(alert_id, record):
    return await asyncio.to_thread(upsert_active_alert, alert_id, record)

async def async_delete_active_alert(alert_id):
    return await asyncio.to_thread(delete_active_alert, alert_id)

async def ensure_indexes():
    await asyncio.to_thread(get_cases_version)


# ── Workspace attachments & media ─────────────────────────────────────────────

# Bind the domain operations after compatibility helpers and read queries exist.
from backend.domains.cases.commands import register_commands
(create_case, assign_case, report_case, save_maintenance_report, add_system_test_note, _close_record, close_case) = register_commands(
    _storage_dir=lambda *args, **kwargs: _storage_dir(*args, **kwargs),
    _upsert_case_row=lambda *args, **kwargs: _upsert_case_row(*args, **kwargs),
    now_iso=lambda *args, **kwargs: now_iso(*args, **kwargs),
    _is_active_live_board_case=lambda *args, **kwargs: _is_active_live_board_case(*args, **kwargs),
    get_case=lambda *args, **kwargs: get_case(*args, **kwargs),
    logger=logger,
)

from backend.domains.cases.workspace import register_workspace
(_record_workspace_move, workspace_write) = register_workspace(
    _storage_dir=lambda *args, **kwargs: _storage_dir(*args, **kwargs),
    _upsert_case_row=lambda *args, **kwargs: _upsert_case_row(*args, **kwargs),
    now_iso=lambda *args, **kwargs: now_iso(*args, **kwargs),
    _close_record=lambda *args, **kwargs: _close_record(*args, **kwargs),
    is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
    workspace_revision=lambda *args, **kwargs: workspace_revision(*args, **kwargs),
    get_case=lambda *args, **kwargs: get_case(*args, **kwargs),
)

from backend.database.repositories.alerts import register_alerts
(_serialize_alert_record, upsert_active_alert, delete_active_alert, save_active_alerts, load_active_alerts, prune_done_active_alerts) = register_alerts(
    _storage_dir=lambda *args, **kwargs: _storage_dir(*args, **kwargs),
    now_iso=lambda *args, **kwargs: now_iso(*args, **kwargs),
)

from backend.domains.cases.lifecycle import register_lifecycle
(_is_active_live_board_case, case_delete_permissions, remove_live_board_case, clear_live_board_cases, close_all_live_board_cases, _PRIVILEGED_DELETE_ROLES, _BOARD_DELETE_ROLES) = register_lifecycle(
    _storage_dir=lambda *args, **kwargs: _storage_dir(*args, **kwargs),
    _upsert_case_row=lambda *args, **kwargs: _upsert_case_row(*args, **kwargs),
    now_iso=lambda *args, **kwargs: now_iso(*args, **kwargs),
    _close_record=lambda *args, **kwargs: _close_record(*args, **kwargs),
    is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
    workspace_revision=lambda *args, **kwargs: workspace_revision(*args, **kwargs),
    logger=logger,
)

from backend.domains.cases.account_changes import register_account_changes
(sync_user_display_on_cases, bulk_update_user_cases) = register_account_changes(
    _storage_dir=lambda *args, **kwargs: _storage_dir(*args, **kwargs),
    _upsert_case_row=lambda *args, **kwargs: _upsert_case_row(*args, **kwargs),
    now_iso=lambda *args, **kwargs: now_iso(*args, **kwargs),
    _close_record=lambda *args, **kwargs: _close_record(*args, **kwargs),
    is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
    _is_active_live_board_case=lambda *args, **kwargs: _is_active_live_board_case(*args, **kwargs),
)

from backend.domains.cases.attachments import register_attachments
(_sanitize_attachment_filename, _can_edit_attachment, workspace_attachment_write, workspace_telegram_media_remove, workspace_attachment_lookup) = register_attachments(
    _storage_dir=lambda *args, **kwargs: _storage_dir(*args, **kwargs),
    _upsert_case_row=lambda *args, **kwargs: _upsert_case_row(*args, **kwargs),
    now_iso=lambda *args, **kwargs: now_iso(*args, **kwargs),
    is_maintenance_report=lambda *args, **kwargs: is_maintenance_report(*args, **kwargs),
    get_case=lambda *args, **kwargs: get_case(*args, **kwargs),
)

from backend.domains.cases.history import register_history
(get_global_workspace_history, _GLOBAL_HISTORY_CATEGORY) = register_history(
    _storage_dir=lambda *args, **kwargs: _storage_dir(*args, **kwargs),
)

