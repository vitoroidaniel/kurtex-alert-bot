"""Case creation, assignment, reporting and completion."""
from __future__ import annotations
import json
from typing import Optional
from backend.core.app_time import parse_timestamp
from backend.core.test_case_rules import TEST_LANE_STAGE
from backend.core.test_case_rules import should_auto_move_to_test_lane
from backend.storage import db


def register_commands(_storage_dir, _upsert_case_row, now_iso, _is_active_live_board_case, get_case, logger):
    def create_case(
        case_id: str,
        driver_name: str,
        driver_username: Optional[str],
        group_name: str,
        description: str,
    ) -> dict:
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
        with db.write_tx(_storage_dir(), case_id=case_id) as conn:
            _upsert_case_row(conn, case)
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
        with db.write_tx(_storage_dir(), case_id=case_id) as conn:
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
        with db.write_tx(_storage_dir(), case_id=case_id) as conn:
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


    def save_maintenance_report(case_id: str, data: dict, report_text: str, media: list) -> Optional[dict]:
        """Persist report fields atomically without reopening a concurrently closed case."""
        saved_snapshot = None
        storage_dir = _storage_dir()
        with db.write_tx(storage_dir, case_id=case_id) as conn:
            row = conn.execute("SELECT data_json FROM cases WHERE id=?", (case_id,)).fetchone()
            if not row:
                return None
            case = json.loads(row["data_json"])
            for field in (
                "vehicle_type", "unit_number", "load_type", "location", "priority",
                "pickup", "delivery", "comments", "setpoint", "current_temp", "temp_recorder",
            ):
                case[field] = data.get("load" if field == "load_type" else field, "")
            now = now_iso()
            case.update({
                "report_driver": data.get("driver", ""),
                "issue_text":    data.get("issue", ""),
                "report_text":   report_text,
                "report_data":   dict(data),
                "media":         media,
                "reported_at":   now,
                "updated_at":    now,
            })
            if case.get("status") != "done" and not case.get("closed_at"):
                case["status"] = "reported"
                if not case.get("notes"):
                    case["notes"] = "case reported"
                if not case.get("board_stage") and not case.get("test_lane_overridden") and should_auto_move_to_test_lane(case):
                    case["board_stage"] = TEST_LANE_STAGE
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

        with db.write_tx(_storage_dir(), case_id=case_id) as conn:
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
        with db.write_tx(_storage_dir(), case_id=case_id) as conn:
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

    return (create_case, assign_case, report_case, save_maintenance_report, add_system_test_note, _close_record, close_case)
