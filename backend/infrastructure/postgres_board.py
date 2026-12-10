"""PostgreSQL Live Board movement and Undo on verified shadow schemas.

The application must authorize the request and validate target agents and lane
identifiers before calling this repository. It is not a production entry point.
"""
import json
import math
import re
from datetime import datetime, timezone

from psycopg import sql
from backend.core.board_transitions import (
    _board_undo_snapshot, apply_board_move, apply_undo, update_undo,
)
from backend.infrastructure.postgres_case_expenses import CaseConflict, encoded


class PostgresBoard:
    def __init__(self, pg, schema, core_schema, *, revision, is_maintenance_report):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}", schema):
            raise ValueError("Only isolated case rehearsal schemas are supported")
        if core_schema != "kurtex_core_" + schema.removeprefix("kurtex_domain_"):
            raise ValueError("Case and core schemas must belong to the same import")
        self.pg = pg
        self.cases = sql.Identifier(schema, "cases")
        self.events = sql.Identifier(schema, "case_events")
        self.event_seq = sql.Identifier(schema, "case_event_write_id_seq")
        self.meta = sql.Identifier(core_schema, "meta")
        self.revision = revision
        self.is_maintenance_report = is_maintenance_report

    @staticmethod
    def _authorize(actor, case_id):
        if not isinstance(case_id, str) or not 1 <= len(case_id) <= 160:
            raise ValueError("Invalid case ID")
        if not actor.get("id") or actor.get("role") not in (
            "agent", "manager", "admin", "super_admin", "developer"
        ):
            raise PermissionError("Not allowed to move cases")

    def _locked_case(self, conn, case_id):
        row = conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s FOR UPDATE")
                           .format(self.cases), (case_id,)).fetchone()
        if not row:
            raise LookupError("Case not found")
        case = json.loads(row["data_json"])
        if str(case.get("id")) != case_id:
            raise ValueError("Stored case identity mismatch")
        return case

    def _save(self, conn, case, actor, action):
        rank = float(case.get("board_rank") or 0)
        if not math.isfinite(rank):
            raise ValueError("Invalid board rank")
        raw_agent_id = case.get("agent_id")
        agent_id = int(raw_agent_id) if raw_agent_id is not None and str(raw_agent_id).strip() else None
        stage = str(case.get("board_stage") or "")
        conn.execute(sql.SQL("UPDATE {} SET data_json=%s,status=%s,agent_id=%s,"
                             "assigned_at=%s,closed_at=%s,updated_at=%s,board_stage=%s,board_rank=%s WHERE id=%s")
                     .format(self.cases), (encoded(case), case["status"], agent_id,
                        case.get("assigned_at"), case.get("closed_at"), case["updated_at"],
                        stage, rank, str(case["id"])))
        conn.execute(sql.SQL("INSERT INTO {} AS current_meta (key,value) VALUES('cases_version','1') "
                             "ON CONFLICT(key) DO UPDATE SET value=(current_meta.value::bigint+1)::text")
                     .format(self.meta))
        event_id = conn.execute("SELECT nextval(%s::regclass) AS id",
                                (self.event_seq.as_string(conn),)).fetchone()["id"]
        summary = {"status": case["status"], "agent_id": raw_agent_id,
                   "board_stage": stage, "board_rank": rank,
                   "priority": str(case.get("priority") or "normal"),
                   "unit_number": str(case.get("unit_number") or "")}
        conn.execute(sql.SQL("INSERT INTO {} (id,case_id,event_type,actor_id,actor_name,summary_json,created_at) "
                             "VALUES(%s,%s,%s,%s,%s,%s,%s)").format(self.events),
                     (event_id, str(case["id"]), action, str(actor["id"]),
                      str(actor.get("name") or ""), encoded(summary), case["updated_at"]))
        return {"case": case, "revision": self.revision(case), "changed": True}

    def move(self, case_id, actor, payload):
        self._authorize(actor, case_id)
        action = payload.get("action")
        if action not in ("rank", "reassign", "move", "stage"):
            raise ValueError("Unsupported board action")
        if payload.get("board_rank") is not None and not math.isfinite(float(payload["board_rank"])):
            raise ValueError("Invalid board rank")
        with self.pg.transaction() as conn:
            case = self._locked_case(conn, case_id)
            if (case.get("is_test") or case.get("is_testing")) and actor["role"] != "developer":
                raise PermissionError("Test case is read-only")
            if case.get("status") not in ("open", "assigned", "reported") or case.get("closed_at"):
                raise ValueError("Case is closed")
            if payload.get("revision") != self.revision(case) and action != "rank" and not payload.get("allow_concurrent_move"):
                raise CaseConflict("Case changed; refresh before moving")
            before = _board_undo_snapshot(case)
            stamp = datetime.now(timezone.utc).isoformat()
            if not apply_board_move(case, actor, payload, stamp):
                return {"case": case, "revision": self.revision(case), "changed": False}
            update_undo(case, actor, payload, before)
            case["updated_at"] = stamp
            return self._save(conn, case, actor, action)

    def undo(self, case_id, actor, token):
        self._authorize(actor, case_id)
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
            raise ValueError("Invalid undo token")
        with self.pg.transaction() as conn:
            case = self._locked_case(conn, case_id)
            apply_undo(case, actor, token, datetime.now(timezone.utc).isoformat(),
                       self.is_maintenance_report)
            return self._save(conn, case, actor, "undo_move")
