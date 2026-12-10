"""Expense-only PostgreSQL case write repository.

The current application authorization and revision functions are injected.
The isolated rehearsal schema is mandatory until a production schema migration
and full case write parity have been reviewed. Never auto-create live tables.
"""
import hmac
import json
import re
from datetime import datetime, timezone

from psycopg import sql
from backend.infrastructure.case_event_cursor import next_case_event

from backend.ai.fleet_expenses import (
    case_total_cents, expenses_shop_summary, expenses_total_str, normalize_expenses,
)

FINANCIAL_FIELDS = ("amount", "repair_amount", "expenses", "shop_info")


class CaseConflict(RuntimeError):
    """Stale case revision; reload before making another financial edit."""


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class PostgresCaseExpenses:
    def __init__(self, pg, schema, *, can_edit, revision):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}", schema):
            raise ValueError("Only isolated case rehearsal schemas are supported")
        self.pg = pg
        self.cases = sql.Identifier(schema, "cases")
        self.events = sql.Identifier(schema, "case_events")
        self.audit = sql.Identifier(schema, "financial_audit")
        self.meta = sql.Identifier("kurtex_core_" + schema.removeprefix("kurtex_domain_"), "meta")
        self.sequences = {
            "event": sql.Identifier(schema, "case_event_write_id_seq"),
            "audit": sql.Identifier(schema, "financial_audit_write_id_seq"),
        }
        self.can_edit = can_edit
        self.revision = revision

    def prepare_rehearsal(self):
        """One-time sequence migration after exact historical ID reconciliation."""
        with self.pg.transaction() as conn:
            for key, table in (("event", self.events), ("audit", self.audit)):
                conn.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(table))
                row = conn.execute(sql.SQL("SELECT coalesce(max(id),0)+1 AS start FROM {}").format(table)).fetchone()
                conn.execute(sql.SQL("CREATE SEQUENCE {} AS bigint START WITH {}")
                             .format(self.sequences[key], sql.Literal(row["start"])))

    def _next_id(self, conn, kind):
        if kind == "event":
            return next_case_event(conn,self.meta,self.sequences["event"])
        return conn.execute(sql.SQL("SELECT nextval({}::regclass) AS id")
                            .format(sql.Literal(self.sequences[kind].as_string(conn)))).fetchone()["id"]

    def replace_expenses(self, case_id, actor, expenses, *, expected_revision,
                         confirm_clear=False):
        """Replace explicitly supplied breakdown, preserving every unrelated field.

        Caller still enforces request authentication, CSRF and page access.
        No stale-revision merge for money. Historical money fields are recorded
        exactly before normalization, and child notes/files are not rewritten.
        """
        if not isinstance(case_id, str) or not 1 <= len(case_id) <= 160:
            raise ValueError("Invalid case ID")
        if not isinstance(expected_revision, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_revision):
            raise ValueError("A current case revision is required")
        if not isinstance(expenses, list):
            raise ValueError("Explicit expense list required")
        normalized = normalize_expenses(expenses, strict=True)
        actor_id = str(actor.get("id") or "")
        actor_name = str(actor.get("name") or "Agent")[:120]
        with self.pg.transaction() as conn:
            row = conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s FOR UPDATE")
                               .format(self.cases), (case_id,)).fetchone()
            if not row:
                raise LookupError("Case not found")
            case = json.loads(row["data_json"])
            if str(case.get("id")) != case_id:
                raise ValueError("Stored case identity mismatch")
            if not self.can_edit(case, actor):
                raise PermissionError("Case is not editable by this actor")
            if not hmac.compare_digest(self.revision(case), expected_revision):
                raise CaseConflict("Case changed; reload before editing expenses")
            before = {key: case.get(key) for key in FINANCIAL_FIELDS}
            after = {
                "amount": expenses_total_str(normalized),
                "repair_amount": "",
                "expenses": normalized,
                "shop_info": expenses_shop_summary(normalized),
            }
            proposed = dict(case, **after)
            old_cents, new_cents = case_total_cents(case), case_total_cents(proposed)
            # Unknown legacy nonempty values also require explicit confirmation
            # when replacing with a zero/unpriced breakdown.
            has_legacy = bool(str(case.get("amount") or "").strip() or
                              str(case.get("repair_amount") or "").strip() or case.get("expenses"))
            if (old_cents > 0 or has_legacy) and new_cents <= 0 and confirm_clear is not True:
                raise ValueError("Existing repair costs preserved; confirm removal explicitly")
            if before == after:
                return {"case": case, "revision": self.revision(case), "changed": False}
            stamp = datetime.now(timezone.utc).isoformat()
            case.update(after)
            case["updated_at"] = stamp
            if isinstance(case.get("report_data"), dict):
                for key in ("amount", "repair_amount", "shop_info"):
                    if key in case["report_data"]:
                        case["report_data"][key] = after[key]
            case.setdefault("workspace_history", []).append({
                "action": "edit", "author": actor_name, "author_id": actor_id,
                "created_at": stamp, "fields": sorted(FINANCIAL_FIELDS),
                "changes": [{"field": key, "from": str(before[key])[:240],
                             "to": str(after[key])[:240]} for key in FINANCIAL_FIELDS
                            if before[key] != after[key]],
            })
            conn.execute(sql.SQL("UPDATE {} SET data_json=%s,amount=%s,shop_info=%s,updated_at=%s WHERE id=%s")
                         .format(self.cases), (encoded(case), after["amount"], after["shop_info"], stamp, case_id))
            conn.execute(sql.SQL("INSERT INTO {} (id,case_id,event,before_json,after_json,created_at,actor_id,source) "
                                 "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)").format(self.audit),
                         (self._next_id(conn, "audit"), case_id, "update", encoded(before),
                          encoded(after), stamp, actor_id, "postgres-expense-rehearsal"))
            conn.execute(sql.SQL("INSERT INTO {} (id,case_id,event_type,actor_id,actor_name,summary_json,created_at) "
                                 "VALUES(%s,%s,%s,%s,%s,%s,%s)").format(self.events),
                         (self._next_id(conn, "event"), case_id, "edit", actor_id, actor_name,
                          encoded({"status":case.get("status"), "agent_id":case.get("agent_id"),
                                   "board_stage":case.get("board_stage") or "", "board_rank":case.get("board_rank") or 0,
                                   "priority":case.get("priority") or "normal", "unit_number":case.get("unit_number") or ""}), stamp))
            return {"case": case, "revision": self.revision(case), "changed": True}
