"""SQLite-backed case and alert storage with cross-process WAL concurrency.

Replaces full-file JSON rewrites and fcntl locks with indexed SQLite queries on
DATA_DIR/kurtex.sqlite3 while preserving every public function signature.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import sqlite3
import time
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
from backend.core.case_autosave import workspace_edit_base
from backend.core.maintenance_report import apply_report
from backend.core.test_case_rules import TEST_LANE_STAGE, should_auto_move_to_test_lane
from backend.storage import db
from backend.core.attachment_transitions import apply_attachment, _sanitize_attachment_filename, _can_edit_attachment
from backend.core.board_transitions import (
    _board_undo_snapshot, apply_board_move, apply_undo, update_undo,
)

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
            if conn.execute("SELECT 1 FROM cases LIMIT 1").fetchone():
                raise ValueError("Whole-case replacement is disabled on a populated database; use transactional case updates.")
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

def create_case(
    case_id: str,
    driver_name: str,
    driver_username: Optional[str],
    group_name: str,
    description: str,
    *,
    alert_record: Optional[dict] = None,
) -> Optional[dict]:
    case = {
        "id":              case_id,
        "driver_name":     driver_name,
        "driver_username": driver_username,
        "group_name":      group_name,
        "description":     description,
        "opened_at":       now_iso(),
        "assigned_at":     None,
        "closed_at":       None,
        "agent_id":        None,
        "agent_name":      None,
        "agent_username":  None,
        "board_stage":     "",
        "status":          "open",
        "notes":           None,
        "report_msg_id":   None,
    }
    if should_auto_move_to_test_lane(case):
        case["board_stage"] = TEST_LANE_STAGE
    with db.write_tx(_storage_dir()) as conn:
        if alert_record is not None and conn.execute(
            "SELECT 1 FROM cases WHERE id=?", (case_id,)
        ).fetchone():
            return None
        _upsert_case_row(conn, case)
        if alert_record is not None:
            _upsert_active_alert_row(conn, case_id, alert_record)
    logger.info("Case %s created", case_id)
    return case


def assign_case(
    case_id: str,
    agent_id: int,
    agent_name: str,
    agent_username: Optional[str],
    allow_reassign: bool = False,
) -> Optional[dict]:
    """Atomically claim an unassigned case, or explicitly reassign it."""
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            logger.warning("assign_case: %s not found", case_id)
            return None
        case = json.loads(row["data_json"])
        if case.get("status") == "done":
            return None
        previous_agent_id = case.get("agent_id")
        if previous_agent_id is not None and not allow_reassign:
            return None
        assigned_at = now_iso()
        opened_at_dt = parse_timestamp(case.get("opened_at"))
        assigned_at_dt = parse_timestamp(assigned_at)
        response_secs = (
            int((assigned_at_dt - opened_at_dt).total_seconds())
            if opened_at_dt and assigned_at_dt
            else None
        )
        case.update({
            "assigned_at":    assigned_at,
            "agent_id":       agent_id,
            "agent_name":     agent_name,
            "agent_username": agent_username,
            "status":         "assigned",
            "response_secs":  response_secs,
            "reassigned":     bool(previous_agent_id is not None),
        })
        _upsert_case_row(conn, case)
        logger.info("Case %s assigned to %s", case_id, agent_name)
        return dict(case)


def report_case(case_id: str, notes: Optional[str] = "case reported") -> Optional[dict]:
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return None
        case = json.loads(row["data_json"])
        if case.get("status") == "done" or case.get("closed_at"):
            return case
        now = now_iso()
        case.update({"status": "reported", "notes": notes, "reported_at": now, "updated_at": now})
        _upsert_case_row(conn, case)
        return case


def save_maintenance_report(case_id: str, data: dict, report_text: str, media: list, *, delivery_receipt=None) -> Optional[dict]:
    """Persist report fields atomically without reopening a concurrently closed case."""
    saved_snapshot = None
    storage_dir = _storage_dir()
    with db.write_tx(storage_dir) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return None
        case = json.loads(row["data_json"])
        if not apply_report(case, data, report_text, media, now_iso(), delivery_receipt=delivery_receipt):
            return case
        _upsert_case_row(conn, case)
        saved_snapshot = dict(case)
    if saved_snapshot and saved_snapshot.get("status") == "reported" and not saved_snapshot.get("closed_at"):
        from backend.core.test_case_ai import schedule_test_case_review

        schedule_test_case_review(case_id, saved_snapshot, storage_dir=storage_dir)
        refreshed = get_case(case_id)
        if isinstance(refreshed, dict):
            return refreshed
    return saved_snapshot


def add_system_test_note(case_id: str, text: str) -> Optional[dict]:
    """Append an internal System note once for a possible test case without changing its lane."""
    clean_text = " ".join(str(text or "").split()).strip()[:1000]
    if not clean_text:
        return None
    import uuid

    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return None
        case = json.loads(row["data_json"])
        if case.get("status") == "done" or case.get("closed_at"):
            return None
        if str(case.get("board_stage") or "").strip().lower() == TEST_LANE_STAGE:
            return None
        notes = case.setdefault("workspace_notes", [])
        if any(
            isinstance(n, dict) and not n.get("deleted_at") and n.get("kind") == "test_suspect"
            for n in notes
        ):
            return dict(case)
        now = now_iso()
        notes.append({
            "id": f"sys-test-{uuid.uuid4().hex[:12]}",
            "text": clean_text,
            "author": "System",
            "author_id": "system",
            "author_role": "system",
            "system": True,
            "kind": "test_suspect",
            "created_at": now,
            "reply_to_id": None,
            "file_ids": [],
            "mentions": [],
            "pinned": False,
        })
        case["updated_at"] = now
        _upsert_case_row(
            conn,
            case,
            event_type="note",
            actor_id="system",
            actor_name="System",
        )
        return dict(case)


def _close_record(case: dict, notes: Optional[str] = None) -> dict:
    """Shared Telegram/API close transition. Repeated closes preserve history."""
    if case.get("status") == "done":
        return case
    closed_at = now_iso()
    assigned = parse_timestamp(case.get("assigned_at"))
    closed = parse_timestamp(closed_at)
    case.update({
        "closed_at":       closed_at,
        "updated_at":      closed_at,
        "status":          "done",
        "resolution_secs": max(0, int((closed - assigned).total_seconds())) if assigned and closed else None,
    })
    if notes is not None:
        case["notes"] = notes
    return case


def close_case(
    case_id: str,
    notes: Optional[str] = None,
    *,
    replaced_parts: Optional[list[str]] = None,
    parts_replaced: Optional[bool] = None,
    closed_by_id=None,
    closed_by_name: Optional[str] = None,
) -> Optional[dict]:
    """Close from Telegram and leave reported cases open for Live Board review."""
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return None
        case = json.loads(row["data_json"])
        if case.get("status") == "done" or case.get("telegram_closed_at"):
            return dict(case)
        board_active = _is_active_live_board_case(case)
        if board_active and closed_by_id is not None and str(case.get("agent_id")) != str(closed_by_id):
            raise PermissionError("Only the assigned agent can close this report in Telegram.")
        if parts_replaced is not None:
            numbers = [str(part).strip() for part in (replaced_parts or [])]
            if len(numbers) > 20 or any(not number or len(number) > 80 for number in numbers):
                raise ValueError("Invalid replacement part numbers")
            case["parts_replaced"] = bool(parts_replaced)
            case["replaced_parts"] = numbers if parts_replaced else []
            case["replaced_part_numbers"] = ", ".join(case["replaced_parts"])
            case["parts_recorded_at"] = now_iso()
        actor_id = closed_by_id if closed_by_id is not None else case.get("agent_id")
        actor_name = (
            str(closed_by_name).strip()
            if closed_by_name
            else str(case.get("agent_name") or "").strip() or "Telegram Bot"
        )
        if board_active:
            now = now_iso()
            case.update({
                "telegram_closed_at": now,
                "telegram_closed_by_id": actor_id,
                "telegram_closed_by_name": actor_name,
                "updated_at": now,
            })
        else:
            _close_record(case, notes)
            if not case.get("closed_by_id") and actor_id is not None:
                case["closed_by_id"] = actor_id
            if not case.get("closed_by_name"):
                case["closed_by_name"] = actor_name
        _upsert_case_row(
            conn,
            case,
            event_type="telegram_close" if board_active else "close",
            actor_id=str(actor_id or ""),
            actor_name=actor_name,
        )
        conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (case_id,))
        logger.info(
            "Case %s closed; replaced part numbers: %s",
            case_id,
            case.get("replaced_part_numbers") or "none/unspecified",
        )
        return dict(case)


def is_maintenance_report(case: dict) -> bool:
    return bool(
        case.get("status") == "reported"
        or case.get("report_data")
        or (case.get("unit_number") and case.get("issue_text"))
    )


def workspace_can_edit(case: dict, actor: dict) -> bool:
    """Field editing is collaborative; management and test-case rules remain separate."""
    role = str(actor.get("role") or "").strip().lower()
    return (
        bool(actor.get("id"))
        and role in ("agent", "manager", "admin", "super_admin", "developer")
        and (role == "developer" or not bool(case.get("is_test") or case.get("is_testing")))
        and case.get("status") in ("open", "assigned", "reported")
        and not case.get("closed_at")
        and is_maintenance_report(case)
    )


def workspace_revision(case: dict) -> str:
    import hashlib
    from backend.core.case_snapshot import normalize
    return hashlib.sha256(json.dumps(normalize(case), sort_keys=True, default=str).encode()).hexdigest()


# Board transitions are shared by the SQLite and PostgreSQL repositories.


def undo_workspace_move(actor, case_id, token):
    """Consume an actor-bound undo token inside the same case write transaction."""
    if not actor.get("id") or actor.get("role") not in ("agent", "manager", "admin", "super_admin", "developer"):
        raise PermissionError("You cannot undo this move.")
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            raise LookupError("Case not found.")
        case = json.loads(row["data_json"])
        apply_undo(case, actor, token, now_iso(), is_maintenance_report)
        _upsert_case_row(conn, case, event_type="undo_move", actor_id=str(actor["id"]), actor_name=str(actor["name"]))
        return dict(case)


def workspace_write(actor: dict, payload: dict, case_id: Optional[str] = None) -> dict:
    """Run shared workspace mutations inside the existing SQLite transaction."""
    from backend.core.workspace_case_transitions import write_workspace
    from backend.storage.legacy_workspace_transaction import LegacyWorkspaceTransaction
    storage_dir = _storage_dir()
    with db.write_tx(storage_dir) as conn:
        written_case,should_review=write_workspace(
            LegacyWorkspaceTransaction(conn,_upsert_case_row),actor,payload,case_id,
            now_iso=now_iso,is_maintenance_report=is_maintenance_report,
            workspace_can_edit=workspace_can_edit,workspace_revision=workspace_revision,
            close_record=_close_record,should_auto_move_to_test_lane=should_auto_move_to_test_lane,
            board_snapshot=_board_undo_snapshot,board_move=apply_board_move,board_undo=update_undo)
    if should_review and written_case and written_case.get("id"):
        from backend.core.test_case_ai import schedule_test_case_review

        schedule_test_case_review(str(written_case["id"]), written_case, storage_dir=storage_dir)
        refreshed = get_case(str(written_case["id"]))
        if isinstance(refreshed, dict):
            return refreshed
    return written_case


def mark_missed(case_id: str) -> None:
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return
        case = json.loads(row["data_json"])
        if case.get("status") == "open" and case.get("agent_id") is None:
            case["status"] = "missed"
            case["updated_at"] = now_iso()
            _upsert_case_row(conn, case)


def set_report_msg_id(case_id: str, msg_id: int) -> None:
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            return
        case = json.loads(row["data_json"])
        case["report_msg_id"] = msg_id
        _upsert_case_row(conn, case)


# ── Cases — indexed reads ─────────────────────────────────────────────────────

from backend.storage.sqlite_case_queries import SQLiteCaseQueries

# Preserve the public storage API and dynamic test/runtime directory overrides.
_case_queries = SQLiteCaseQueries(lambda: _storage_dir(), today_str=lambda: today_str(),
    utc_now=lambda: utc_now(), chicago_date_str=lambda value: chicago_date_str(value),
    parse_timestamp=lambda value: parse_timestamp(value), week_start_str=lambda: week_start_str(),
    is_maintenance_report=lambda case: is_maintenance_report(case))

get_case = _case_queries.get_case
get_cases_for_agent_today = _case_queries.get_cases_for_agent_today
get_all_cases_for_agent = _case_queries.get_all_cases_for_agent
get_active_cases_for_agent = _case_queries.get_active_cases_for_agent
count_active_cases_for_agent = _case_queries.count_active_cases_for_agent
get_agent_cases_page_data = _case_queries.get_agent_cases_page_data
get_case_or_prefix = _case_queries.get_case_or_prefix
get_active_case_for_agent = _case_queries.get_active_case_for_agent
get_cases_today = _case_queries.get_cases_today
get_cases_between = _case_queries.get_cases_between
get_cases_this_week = _case_queries.get_cases_this_week
get_all_cases = _case_queries.get_all_cases
get_workspace_board_cases = _case_queries.get_workspace_board_cases
get_untouched_unassigned_cases = _case_queries.get_untouched_unassigned_cases


# ── Active alerts — SQLite-backed single-row + bulk sync ──────────────────────

def _serialize_alert_record(record: dict) -> dict:
    r = dict(record)
    if isinstance(r.get("created_at"), datetime):
        r["created_at"] = r["created_at"].isoformat()
    if isinstance(r.get("last_escalated_at"), datetime):
        r["last_escalated_at"] = r["last_escalated_at"].isoformat()
    return r


def _upsert_active_alert_row(conn: sqlite3.Connection, alert_id: str, record: dict) -> None:
    rec = _serialize_alert_record(record)
    tb = rec.get("taken_by")
    tb_id = int(tb[0]) if isinstance(tb, (list, tuple)) and tb else None
    conn.execute(
        """INSERT INTO active_alerts(alert_id, created_at, taken_by_id, data_json, updated_at)
           VALUES(?,?,?,?,?)
           ON CONFLICT(alert_id) DO UPDATE SET
               created_at=excluded.created_at,
               taken_by_id=excluded.taken_by_id,
               data_json=excluded.data_json,
               updated_at=excluded.updated_at""",
        (
            str(alert_id), str(rec.get("created_at") or ""), tb_id,
            json.dumps(rec, separators=(",", ":"), default=str), now_iso(),
        ),
    )


def upsert_active_alert(alert_id: str, record: dict) -> None:
    with db.write_tx(_storage_dir()) as conn:
        _upsert_active_alert_row(conn, alert_id, record)


def save_unassigned_alert_delivery(alert_id: str, record: dict) -> bool:
    """Do not resurrect an alert after the dashboard or an agent claims/closes it."""
    with db.write_tx(_storage_dir()) as conn:
        case = conn.execute(
            "SELECT status, agent_id FROM cases WHERE id=?", (alert_id,)
        ).fetchone()
        if not case or case["status"] not in ("open", "missed") or case["agent_id"] is not None:
            return False
        _upsert_active_alert_row(conn, alert_id, record)
        return True


def delete_active_alert(alert_id: str) -> None:
    with db.write_tx(_storage_dir()) as conn:
        conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (str(alert_id),))


def save_active_alerts(alerts: dict) -> None:
    now = now_iso()
    with db.write_tx(_storage_dir()) as conn:
        conn.execute("DELETE FROM active_alerts")
        for aid, record in alerts.items():
            rec = _serialize_alert_record(record)
            tb = rec.get("taken_by")
            tb_id = int(tb[0]) if isinstance(tb, (list, tuple)) and tb else None
            conn.execute(
                """INSERT INTO active_alerts(alert_id, created_at, taken_by_id, data_json, updated_at)
                   VALUES(?,?,?,?,?)""",
                (
                    str(aid),
                    str(rec.get("created_at") or ""),
                    tb_id,
                    json.dumps(rec, separators=(",", ":"), default=str),
                    now,
                ),
            )


def load_active_alerts() -> dict:
    """Load persisted open/non-done alerts in one indexed JOIN (zero O(K*N) loops)."""
    with db.read_conn(_storage_dir()) as conn:
        rows = conn.execute(
            """SELECT a.alert_id, a.data_json
               FROM active_alerts a
               LEFT JOIN cases c ON c.id = a.alert_id
               WHERE c.status IS NULL OR c.status != 'done'""",
        ).fetchall()
    return {r["alert_id"]: json.loads(r["data_json"]) for r in rows}


def prune_done_active_alerts() -> int:
    with db.write_tx(_storage_dir()) as conn:
        cur = conn.execute(
            "DELETE FROM active_alerts WHERE alert_id IN (SELECT id FROM cases WHERE status='done')"
        )
        return cur.rowcount


# ── Async wrappers ────────────────────────────────────────────────────────────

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

async def async_create_alert_case(case_id, driver_name, driver_username, group_name, description, alert_record):
    """Commit the case and its initial delivery state in one transaction."""
    return await asyncio.to_thread(
        create_case, case_id, driver_name, driver_username, group_name, description,
        alert_record=alert_record,
    )


async def async_save_unassigned_alert_delivery(alert_id, record):
    return await asyncio.to_thread(save_unassigned_alert_delivery, alert_id, record)


async def async_assign_case(case_id, agent_id, agent_name, agent_username, allow_reassign=False):
    return await asyncio.to_thread(
        assign_case, case_id, agent_id, agent_name, agent_username, allow_reassign
    )

async def async_save_maintenance_report(case_id, data, report_text, media, *, delivery_receipt=None):
    return await asyncio.to_thread(
        save_maintenance_report, case_id, data, report_text, media, delivery_receipt=delivery_receipt,
    )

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


def _is_active_live_board_case(case: dict) -> bool:
    return (
        isinstance(case, dict)
        and is_maintenance_report(case)
        and not case.get("board_hidden")
        and case.get("status") == "reported"
        and not case.get("closed_at")
        and (chicago_date_str(case.get("reported_at")) or "") >= "2026-10-12"
    )


_PRIVILEGED_DELETE_ROLES = ("developer", "super_admin", "admin", "manager")
_BOARD_DELETE_ROLES = (*_PRIVILEGED_DELETE_ROLES, "agent")


def case_delete_permissions(case: dict | None, actor_or_role, *, has_cases_access: bool = True) -> tuple[bool, bool]:
    """Return `(can_delete_board, can_delete_permanent)` for an actor or role on a case."""
    if not has_cases_access:
        return (False, False)
    if isinstance(actor_or_role, dict):
        role = str(actor_or_role.get("role") or "").lower()
    else:
        role = str(actor_or_role or "").lower()
    is_test = bool((case or {}).get("is_test") or (case or {}).get("is_testing"))
    if is_test and role != "developer":
        return (False, False)
    return (role in _BOARD_DELETE_ROLES, role in _PRIVILEGED_DELETE_ROLES)


def remove_live_board_case(actor: dict, case_id: str, *, mode: str, revision: str) -> dict:
    """Hide one card or delete its stored content, under the same writer lock.

    A content-free deletion event remains so connected boards receive a removal.
    Uploaded files are cleaned by the API after this transaction commits.
    """
    role = str((actor or {}).get("role") or "").lower()
    if mode not in ("board", "permanent"):
        raise ValueError("Choose board removal or permanent deletion.")
    can_board, can_permanent = case_delete_permissions(None, role)
    if mode == "permanent" and not can_permanent:
        raise PermissionError("Only managers and developers can permanently delete cases.")
    if mode == "board" and not can_board:
        raise PermissionError("You do not have permission to delete cases from the board.")
    from backend.storage.board_order import KEY as BOARD_ORDER_KEY

    now = now_iso()
    actor_id = str(actor.get("id") or "")
    actor_name = str(actor.get("name") or ("Agent" if role == "agent" else "Manager"))
    media_ids = []
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        if not row:
            raise LookupError("Case not found. It may already have been deleted.")
        case = json.loads(row["data_json"])
        if not is_maintenance_report(case):
            raise ValueError("Only maintenance report cases can be deleted here.")
        can_board_case, can_perm_case = case_delete_permissions(case, role)
        if not (can_perm_case if mode == "permanent" else can_board_case):
            raise PermissionError("This test case is read-only for non-developers.")
        if not revision or revision != workspace_revision(case):
            raise ValueError("This report changed. Review it again before deleting.")
        conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (case_id,))
        if mode == "board":
            if case.get("status") != "done":
                _close_record(case)
                case.update({"closed_by_id": actor.get("id"), "closed_by_name": actor_name})
            case.update({"board_hidden": True, "board_hidden_at": now,
                         "board_hidden_by": actor_name, "updated_at": now})
            case.setdefault("workspace_history", []).append({
                "action": "board_cleared", "author": actor_name, "author_id": actor_id,
                "author_role": role, "scope": "single", "created_at": now,
            })
            _upsert_case_row(conn, case, event_type="board_cleared",
                             actor_id=actor_id, actor_name=actor_name)
        else:
            from backend.storage import recycle_bin
            recycle_bin.archive(conn, case_id, row["data_json"], actor_id, actor_name)
            deleted_snapshot = {
                "case_id": case_id,
                "unit_number": str(case.get("unit_number") or "").strip(),
                "vehicle_type": str(case.get("vehicle_type") or "").strip(),
                "driver_name": str(case.get("report_driver") or case.get("driver_name") or "").strip(),
                "issue_text": str(case.get("report_issue") or case.get("description") or "").strip()[:260],
                "shop_info": str(case.get("shop_info") or "").strip()[:140],
                "amount": str(case.get("amount") or "").strip()[:48],
                "priority": str(case.get("priority") or "normal").strip(),
                "board_stage": str(case.get("board_stage") or "").strip(),
                "status": str(case.get("status") or "").strip(),
                "agent_name": str(case.get("agent_name") or "").strip(),
                "is_test": bool(case.get("is_test") or case.get("is_testing")),
                "actor_id": actor_id,
                "actor_name": actor_name,
                "actor_role": role,
                "created_at": now,
            }
            for media in case.get("media") or []:
                if isinstance(media, dict):
                    file_id = media.get("file_id") or media.get("id")
                elif isinstance(media, (list, tuple)) and len(media) >= 2:
                    file_id = media[1]
                else:
                    continue
                if file_id:
                    media_ids.append(str(file_id))
            for table in ("case_notes", "case_attachments", "case_events", "workspace_presence"):
                conn.execute(f"DELETE FROM {table} WHERE case_id=?", (case_id,))
            for notification in conn.execute("SELECT id, data_json FROM notifications").fetchall():
                try:
                    data = json.loads(notification["data_json"])
                except (TypeError, ValueError):
                    continue
                if isinstance(data, dict) and str(data.get("case_id") or "") == case_id:
                    conn.execute("DELETE FROM notifications WHERE id=?", (notification["id"],))
            for pref in conn.execute("SELECT user_id, data_json FROM preferences").fetchall():
                try:
                    data = json.loads(pref["data_json"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                before = json.dumps(data)
                if isinstance(data.get("case_reads"), dict):
                    data["case_reads"].pop(case_id, None)
                board = data.get("workspace_board")
                if isinstance(board, dict) and isinstance(board.get("watchlist_ids"), list):
                    board["watchlist_ids"] = [cid for cid in board["watchlist_ids"] if str(cid) != case_id]
                if json.dumps(data) != before:
                    conn.execute("UPDATE preferences SET data_json=?, updated_at=? WHERE user_id=?",
                                 (json.dumps(data, separators=(",", ":")), now, pref["user_id"]))
            conn.execute("DELETE FROM cases WHERE id=?", (case_id,))
            # Keep case_events deletion sync marker content-free; persist global audit summary separately.
            db.append_case_event(conn, case_id, "deleted", created_at=now)
            audit_row = conn.execute(
                "SELECT version, data_json FROM kv_state WHERE key=?", ("workspace_deleted_records",)
            ).fetchone()
            audit_list = []
            audit_ver = 0
            if audit_row:
                audit_ver = int(audit_row["version"] or 0)
                try:
                    parsed_audit = json.loads(audit_row["data_json"])
                    if isinstance(parsed_audit, list):
                        audit_list = [r for r in parsed_audit if isinstance(r, dict) and str(r.get("case_id") or "") != case_id]
                except (TypeError, ValueError):
                    audit_list = []
            audit_list.insert(0, deleted_snapshot)
            audit_list = audit_list[:400]
            conn.execute(
                "INSERT INTO kv_state(key, version, data_json) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET version=excluded.version, data_json=excluded.data_json",
                ("workspace_deleted_records", audit_ver + 1, json.dumps(audit_list, separators=(",", ":"))),
            )
            db.bump_version(conn, "cases_version")

        order = conn.execute("SELECT version, data_json FROM kv_state WHERE key=?", (BOARD_ORDER_KEY,)).fetchone()
        if order:
            groups = json.loads(order["data_json"])
            if isinstance(groups, dict):
                groups = {k: [cid for cid in ids if str(cid) != case_id]
                          for k, ids in groups.items() if isinstance(ids, list)}
                conn.execute("UPDATE kv_state SET version=?, data_json=? WHERE key=?",
                             (int(order["version"]) + 1, json.dumps(groups, separators=(",", ":")), BOARD_ORDER_KEY))
    return {"deleted_id": case_id, "preserved_in_db": mode == "board", "mode": mode,
            "media_ids": media_ids, "recycled": mode == "permanent"}


def clear_live_board_cases(actor: dict, *, scope: str = "active") -> dict:
    """Remove cards from Live Board while keeping every case record safely in the database."""
    role = str((actor or {}).get("role") or "").lower()
    if role != "developer":
        raise PermissionError("Only developers can clear the Live Board.")
    clean_scope = str(scope or "active").strip().lower()
    if clean_scope not in ("active", "active_and_done", "test_only"):
        raise ValueError("Choose a valid Live Board clear scope.")

    from backend.storage.board_order import KEY as BOARD_ORDER_KEY

    sdir = _storage_dir()
    deleted_ids: list[str] = []
    now = now_iso()
    actor_id = str(actor.get("id") or "")
    actor_name = str(actor.get("name") or "Manager").strip() or "Manager"

    with db.write_tx(sdir) as conn:
        rows = conn.execute(
            "SELECT id, status, closed_at, data_json FROM cases WHERE status IN ('reported', 'done')"
        ).fetchall()
        for row in rows:
            try:
                c = json.loads(row["data_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(c, dict) or c.get("board_hidden"):
                continue
            cid = str(c.get("id") or row["id"] or "").strip()
            if not cid or not is_maintenance_report(c):
                continue
            is_active = _is_active_live_board_case(c)
            is_ws_done = c.get("status") == "done" and any(
                isinstance(h, dict) and h.get("action") == "close"
                for h in (c.get("workspace_history") or [])
            )
            is_test_card = (
                str(c.get("board_stage") or "").strip().lower() == TEST_LANE_STAGE
                or bool(c.get("is_test") or c.get("is_testing"))
            )
            if clean_scope == "active" and not is_active:
                continue
            if clean_scope == "test_only" and not (is_active and is_test_card):
                continue
            if clean_scope == "active_and_done" and not (is_active or is_ws_done):
                continue

            if c.get("status") != "done":
                _close_record(c)
                c.setdefault("closed_by_id", actor.get("id"))
                c.setdefault("closed_by_name", actor_name)
            c["board_hidden"] = True
            c["board_hidden_at"] = now
            c["board_hidden_by"] = actor_name
            c["updated_at"] = now
            c.setdefault("workspace_history", []).append({
                "action": "board_cleared",
                "author": actor_name,
                "author_id": actor_id,
                "scope": clean_scope,
                "created_at": now,
            })
            _upsert_case_row(
                conn,
                c,
                event_type="board_cleared",
                actor_id=actor_id,
                actor_name=actor_name,
            )
            deleted_ids.append(cid)

        if deleted_ids:
            for idx in range(0, len(deleted_ids), 250):
                batch = deleted_ids[idx:idx + 250]
                placeholders = ",".join("?" for _ in batch)
                conn.execute(f"DELETE FROM active_alerts WHERE alert_id IN ({placeholders})", batch)

            order_row = conn.execute("SELECT version, data_json FROM kv_state WHERE key=?", (BOARD_ORDER_KEY,)).fetchone()
            if order_row:
                try:
                    groups = json.loads(order_row["data_json"])
                except (TypeError, ValueError):
                    groups = {}
                if isinstance(groups, dict):
                    deleted_set = set(deleted_ids)
                    cleaned_groups = {
                        k: [x for x in v if x not in deleted_set]
                        for k, v in groups.items()
                        if isinstance(v, list)
                    }
                    conn.execute(
                        "UPDATE kv_state SET version=?, data_json=? WHERE key=?",
                        (int(order_row["version"]) + 1, json.dumps(cleaned_groups, separators=(",", ":")), BOARD_ORDER_KEY),
                    )
            db.bump_version(conn, "cases_version")

    logger.warning(
        "Live Board cards archived from board by %s (%s): scope=%s count=%d (cases preserved in SQLite)",
        actor_name,
        actor_id,
        clean_scope,
        len(deleted_ids),
    )
    return {
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
        "preserved_in_db": True,
        "scope": clean_scope,
    }


def close_all_live_board_cases(actor: dict, *, scope: str = "active") -> dict:
    """Close all active Live Board cards in a single transaction (Managers/Developers only)."""
    role = str((actor or {}).get("role") or "").lower()
    if role not in ("developer", "super_admin"):
        raise PermissionError("Only managers and developers can bulk-close the Live Board.")
    clean_scope = str(scope or "active").strip().lower()
    if clean_scope not in ("active", "test_only"):
        raise ValueError("Choose a valid close-all scope.")

    sdir = _storage_dir()
    is_dev = role == "developer"
    actor_id = str(actor.get("id") or "")
    actor_name = str(actor.get("name") or "Manager").strip() or "Manager"
    now = now_iso()
    closed_ids: list[str] = []
    skipped_count = 0

    with db.write_tx(sdir) as conn:
        rows = conn.execute(
            "SELECT id, data_json FROM cases WHERE status='reported' AND (closed_at IS NULL OR closed_at='')"
        ).fetchall()
        for row in rows:
            try:
                c = json.loads(row["data_json"])
            except (TypeError, ValueError):
                continue
            if not _is_active_live_board_case(c):
                continue
            is_test_card = (
                str(c.get("board_stage") or "").strip().lower() == TEST_LANE_STAGE
                or bool(c.get("is_test") or c.get("is_testing"))
            )
            if clean_scope == "test_only" and not is_test_card:
                continue
            if bool(c.get("is_test") or c.get("is_testing")) and not is_dev:
                skipped_count += 1
                continue
            cid = str(c.get("id") or row["id"] or "").strip()
            if not cid:
                continue
            _close_record(c)
            c["closed_by_id"] = actor.get("id")
            c["closed_by_name"] = actor_name
            c.setdefault("workspace_history", []).append({
                "action": "close",
                "author": actor_name,
                "author_id": actor_id,
                "created_at": now,
                "fields": [],
            })
            _upsert_case_row(
                conn,
                c,
                event_type="close",
                actor_id=actor_id,
                actor_name=actor_name,
            )
            conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (cid,))
            closed_ids.append(cid)

    return {
        "closed_ids": closed_ids,
        "closed_count": len(closed_ids),
        "skipped_count": skipped_count,
        "scope": clean_scope,
    }


def sync_user_display_on_cases(user_id: int, name: str, username: str) -> int:
    """Propagate a user's updated display name/@username across active cases and notes."""
    sdir = _storage_dir()
    clean_name = str(name or "").strip()
    clean_uname = str(username or "").strip().lstrip("@")
    uid_str = str(user_id)
    updated = 0
    now = now_iso()
    with db.write_tx(sdir) as conn:
        rows = conn.execute("SELECT id, data_json FROM cases").fetchall()
        for r in rows:
            try:
                c = json.loads(r["data_json"])
            except Exception:
                continue
            if not isinstance(c, dict):
                continue
            changed = False
            if str(c.get("agent_id") or "") == uid_str and c.get("status") in ("open", "assigned", "reported"):
                if c.get("agent_name") != clean_name or c.get("agent_username", "") != clean_uname:
                    c["agent_name"] = clean_name
                    c["agent_username"] = clean_uname
                    changed = True
            if clean_name:
                for note in (c.get("workspace_notes") or []):
                    if isinstance(note, dict) and str(note.get("author_id") or "").strip() == uid_str:
                        if note.get("author") != clean_name:
                            note["author"] = clean_name
                            changed = True
            if not changed:
                continue
            c["updated_at"] = now
            _upsert_case_row(conn, c, event_type="updated", actor_id=uid_str, actor_name=clean_name)
            updated += 1
        if clean_name:
            try:
                conn.execute(
                    "UPDATE case_notes SET author_name=? WHERE author_id=?",
                    (clean_name, uid_str),
                )
            except Exception:
                pass
    return updated


def bulk_update_user_cases(actor: dict, target_user_id: int, payload: dict) -> dict:
    """Batch-edit a specific user's Live Board cases (Managers/Developers only)."""
    role = str((actor or {}).get("role") or "").lower()
    if role not in ("developer", "super_admin", "admin", "manager"):
        raise PermissionError("Only managers and developers can edit user case batches.")
    if not isinstance(payload, dict):
        raise ValueError("Invalid update payload.")

    from backend.storage.board_order import allowed_stages
    from backend.storage.user_store import get_user

    sdir = _storage_dir()
    is_dev = role == "developer"
    actor_id = str(actor.get("id") or "")
    actor_name = str(actor.get("name") or "Manager").strip() or "Manager"
    now = now_iso()

    case_ids_filter = payload.get("case_ids")
    selected_set = (
        {str(x).strip() for x in case_ids_filter if str(x or "").strip()}
        if isinstance(case_ids_filter, list) and case_ids_filter
        else None
    )

    if not selected_set or len(selected_set) > 100:
        raise ValueError("Explicitly select between 1 and 100 cases for a bulk change.")

    bulk_action = str(payload.get("bulk_action") or "").strip().lower()
    if bulk_action not in ("", "close", "reopen", "clear_from_board"):
        raise ValueError("Choose a valid bulk action.")

    has_reassign = "reassign_to_id" in payload and str(payload.get("reassign_to_id") or "").strip() != ""
    target_assignee = None
    unassign = False
    if has_reassign:
        raw_target = str(payload.get("reassign_to_id") or "").strip()
        if raw_target == "unassigned":
            unassign = True
        else:
            if not raw_target.isdecimal():
                raise ValueError("Choose a valid teammate to reassign cases to.")
            target_assignee = get_user(int(raw_target))
            if not target_assignee:
                raise ValueError("Target agent account not found.")

    has_stage = "board_stage" in payload and payload.get("board_stage") is not None
    stage_val = None
    if has_stage:
        stage_val = str(payload.get("board_stage") or "").strip()
        if stage_val not in allowed_stages(sdir):
            raise ValueError("Choose a valid workflow stage.")

    has_prio = "priority" in payload and str(payload.get("priority") or "").strip() != ""
    prio_val = None
    if has_prio:
        prio_val = str(payload.get("priority") or "").strip().lower()
        if prio_val not in ("low", "medium", "high", "normal"):
            raise ValueError("Choose a valid priority.")

    has_shop = "shop_info" in payload and payload.get("shop_info") is not None
    shop_val = str(payload.get("shop_info") or "").strip()[:320] if has_shop else None

    if not any([bulk_action, has_reassign, has_stage, has_prio, has_shop]):
        raise ValueError("Choose at least one field or action to apply.")

    updated_ids: list[str] = []
    skipped_count = 0

    with db.write_tx(sdir) as conn:
        rows = conn.execute(
            "SELECT id, data_json FROM cases WHERE agent_id=? AND status IN ('reported', 'done')",
            (int(target_user_id),),
        ).fetchall()
        for row in rows:
            try:
                c = json.loads(row["data_json"])
            except Exception:
                continue
            if not isinstance(c, dict) or not is_maintenance_report(c):
                continue
            cid = str(c.get("id") or row["id"] or "").strip()
            if selected_set is not None and cid not in selected_set:
                continue
            is_active = _is_active_live_board_case(c)
            is_ws_done = c.get("status") == "done" and not c.get("board_hidden") and any(
                isinstance(h, dict) and h.get("action") == "close"
                for h in (c.get("workspace_history") or [])
            )
            if bulk_action == "reopen":
                if c.get("status") != "done" and not c.get("board_hidden"):
                    continue
            elif not is_active and not (bulk_action == "clear_from_board" and is_ws_done):
                continue

            if bool(c.get("is_test") or c.get("is_testing")) and not is_dev:
                skipped_count += 1
                continue

            if bulk_action == "reopen":
                c.update({
                    "status": "reported",
                    "reported_at": c.get("reported_at") or now,
                    "closed_at": None,
                    "closed_by_id": None,
                    "closed_by_name": None,
                    "resolution_secs": None,
                    "board_hidden": False,
                    "reopened_at": now,
                    "reopened_by_id": actor.get("id"),
                    "reopened_by_name": actor_name,
                })
                c.pop("board_hidden_at", None)
                c.pop("board_hidden_by", None)

            if unassign:
                c["agent_id"] = None
                c["agent_name"] = "Unassigned"
                c["agent_username"] = ""
            elif target_assignee is not None:
                c["agent_id"] = int(payload["reassign_to_id"])
                c["agent_name"] = str(target_assignee.get("name") or "")
                c["agent_username"] = str(target_assignee.get("username") or "").lstrip("@")

            if has_stage:
                c["board_stage"] = stage_val
            if has_prio:
                c["priority"] = prio_val
            if has_shop:
                c["shop_info"] = shop_val

            if bulk_action == "close" and c.get("status") != "done":
                _close_record(c)
                c["closed_by_id"] = actor.get("id")
                c["closed_by_name"] = actor_name
                c.setdefault("workspace_history", []).append({
                    "action": "close",
                    "author": actor_name,
                    "author_id": actor_id,
                    "created_at": now,
                    "fields": [],
                })
                conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (cid,))
            elif bulk_action == "clear_from_board":
                if c.get("status") != "done":
                    _close_record(c)
                    c.setdefault("closed_by_id", actor.get("id"))
                    c.setdefault("closed_by_name", actor_name)
                c["board_hidden"] = True
                c["board_hidden_at"] = now
                c["board_hidden_by"] = actor_name
                conn.execute("DELETE FROM active_alerts WHERE alert_id=?", (cid,))

            c["updated_at"] = now
            c.setdefault("workspace_history", []).append({
                "action": "user_bulk_edit",
                "author": actor_name,
                "author_id": actor_id,
                "created_at": now,
                "bulk_action": bulk_action or "edit",
            })
            _upsert_case_row(conn, c, event_type=bulk_action or "updated", actor_id=actor_id, actor_name=actor_name)
            updated_ids.append(cid)

    return {"updated_ids": updated_ids, "updated_count": len(updated_ids), "skipped_count": skipped_count}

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

def workspace_attachment_write(
    actor,
    case_id,
    attachment=None,
    remove_id=None,
    rename_id=None,
    new_name=None,
    update_id=None,
    updates=None,
    new_version_id=None,
    version_meta=None,
):
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        case = json.loads(row["data_json"]) if row else None
        changed, result = apply_attachment(
            case, actor, now_iso=now_iso, is_maintenance_report=is_maintenance_report,
            attachment=attachment, remove_id=remove_id, rename_id=rename_id,
            new_name=new_name, update_id=update_id, updates=updates,
            new_version_id=new_version_id, version_meta=version_meta,
        )
        if changed:
            _upsert_case_row(conn, case)
        return result


def workspace_telegram_media_remove(actor, case_id: str, index: int):
    with db.write_tx(_storage_dir()) as conn:
        row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
        case = json.loads(row["data_json"]) if row else None
        if not case or not is_maintenance_report(case):
            raise LookupError("Case not found.")
        if bool(case.get("is_test") or case.get("is_testing")) and str(actor.get("role") or "").lower() != "developer":
            raise PermissionError("This case is marked as Test and is read-only for non-developers.")
        if actor["role"] not in ("developer", "super_admin") and str(case.get("agent_id")) != str(actor["id"]):
            raise PermissionError("You cannot manage this case.")
        media = case.get("media") or []
        if not isinstance(media, list) or not 0 <= index < len(media):
            raise LookupError("Telegram attachment not found.")
        removed = media.pop(index)
        case["media"] = media
        case["updated_at"] = now_iso()
        media_type = ""
        if isinstance(removed, (list, tuple)) and removed:
            media_type = str(removed[0])
        elif isinstance(removed, dict):
            media_type = str(removed.get("type", ""))
        case.setdefault("workspace_history", []).append({
            "action": "telegram_attachment_removed",
            "author": actor.get("name", "Team member"),
            "created_at": now_iso(),
            "media_type": media_type[:30],
        })
        _upsert_case_row(conn, case)
        return removed


def workspace_attachment_lookup(case_id, attachment_id):
    case = get_case(case_id)
    if not case or not is_maintenance_report(case):
        raise LookupError("Case not found.")
    item = next((x for x in case.get("workspace_attachments", []) if x.get("id") == attachment_id), None)
    if not item:
        raise LookupError("Attachment not found.")
    return dict(case), dict(item)


def get_global_workspace_history(*, actor_filter="all", action_filter="all", days=30, query="", include_test=False, limit=80, offset=0):
    from backend.core.workspace_history import get_global_workspace_history as query_history
    return query_history(lambda:db.read_conn(_storage_dir()),actor_filter=actor_filter,action_filter=action_filter,
        days=days,query=query,include_test=include_test,limit=limit,offset=offset)
