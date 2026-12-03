"""Native parameterized case queries, bounded lookups and read snapshots."""
from __future__ import annotations
import json
from datetime import timedelta
from typing import Optional
from backend.core.app_time import chicago_date_str, parse_timestamp, today_str, utc_now, week_start_str
from backend.database.transactions import repository_cursor


class CaseReadRepository:
    def __init__(self, db, storage_dir, is_maintenance_report):
        self.db = db
        self.storage_dir = storage_dir
        self.is_maintenance_report = is_maintenance_report

    def get_case(self, case_id: str) -> Optional[dict]:
        with repository_cursor(self.db, self.storage_dir()) as conn:
            row = conn.execute("SELECT data_json FROM cases WHERE id=%s", (case_id,)).fetchone()
            return json.loads(row["data_json"]) if row else None


    def get_cases_by_ids(self, case_ids) -> dict[str, dict]:
        """Read changed cases in bounded batches using one connection and read snapshot.

        Missing IDs are omitted, preserving the delta endpoint's deletion semantics.
        """
        ids = list(dict.fromkeys(str(value) for value in case_ids if value is not None and str(value)))
        if not ids:
            return {}
        result = {}
        with repository_cursor(self.db, self.storage_dir()) as conn:
            for offset in range(0, len(ids), 400):
                chunk = ids[offset:offset + 400]
                placeholders = ",".join("%s" for _ in chunk)
                for row in conn.execute(
                    f"SELECT id, data_json FROM cases WHERE id IN ({placeholders})", chunk
                ):
                    result[str(row["id"])] = json.loads(row["data_json"])
        return result


    def get_cases_for_agent_today(self, agent_id: int) -> list[dict]:
        today = today_str()
        cutoff = (utc_now() - timedelta(days=2)).isoformat()
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(
                "SELECT data_json FROM cases WHERE agent_id=%s AND assigned_at IS NOT NULL AND assigned_at >= %s ORDER BY assigned_at DESC",
                (int(agent_id), cutoff),
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if chicago_date_str(c.get("assigned_at")) == today]


    def get_all_cases_for_agent(self, agent_id: int) -> list[dict]:
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(
                "SELECT data_json FROM cases WHERE agent_id=%s ORDER BY opened_at DESC",
                (int(agent_id),),
            ).fetchall()
        return [json.loads(r["data_json"]) for r in rows]


    def get_active_cases_for_agent(self, 
        agent_id: int,
        status_filter: Optional[str] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict]:
        """Indexed lookup of active unassigned-report cases for Telegram bot (reported cases live only on Live Board)."""
        if status_filter == "reported":
            return []
        sql = "SELECT data_json FROM cases WHERE agent_id=%s AND status='assigned' ORDER BY opened_at DESC"
        params: list = [int(agent_id)]
        if limit is not None:
            sql += " LIMIT %s OFFSET %s"
            params.extend([int(limit), max(0, int(offset))])
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [json.loads(r["data_json"]) for r in rows]


    def count_active_cases_for_agent(self, agent_id: int) -> dict[str, int]:
        """Return Telegram bot active case counts (reported cases live only on Live Board)."""
        with repository_cursor(self.db, self.storage_dir()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM cases WHERE agent_id=%s AND status='assigned'",
                (int(agent_id),),
            ).fetchone()
        assigned_cnt = int(row["cnt"]) if row else 0
        return {"assigned": assigned_cnt, "reported": 0, "total": assigned_cnt}


    def get_agent_cases_page_data(self, 
        agent_id: int,
        status_filter: Optional[str] = None,
        page: int = 0,
        per_page: int = 5,
    ) -> tuple[dict[str, int], str, int, int, list[dict]]:
        """Fetch counts + paginated Telegram bot active cases (status='assigned' only)."""
        flt = "assigned" if status_filter == "assigned" else "all"
        per_page = max(1, int(per_page))
        with repository_cursor(self.db, self.storage_dir()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM cases WHERE agent_id=%s AND status='assigned'",
                (int(agent_id),),
            ).fetchone()
            assigned_cnt = int(row["cnt"]) if row else 0
            counts = {"assigned": assigned_cnt, "reported": 0, "total": assigned_cnt}
            if counts["total"] == 0:
                return counts, flt, 1, 0, []

            total_pages = max(1, ((assigned_cnt - 1) // per_page) + 1)
            clamped_page = max(0, min(int(page), total_pages - 1))
            offset = clamped_page * per_page

            batch_rows = conn.execute(
                "SELECT data_json FROM cases WHERE agent_id=%s AND status='assigned' ORDER BY opened_at DESC LIMIT %s OFFSET %s",
                [int(agent_id), per_page, offset],
            ).fetchall()
        return counts, flt, total_pages, clamped_page, [json.loads(r["data_json"]) for r in batch_rows]


    def get_case_or_prefix(self, case_id: str) -> tuple[Optional[dict], bool]:
        """Resolve an exact case ID or unique prefix directly in the database (returns (case, ambiguous))."""
        cid = (case_id or "").strip()
        if not cid:
            return None, False
        with repository_cursor(self.db, self.storage_dir()) as conn:
            row = conn.execute("SELECT data_json FROM cases WHERE id=%s", (cid,)).fetchone()
            if row:
                return json.loads(row["data_json"]), False
            escaped = cid.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            rows = conn.execute(
                "SELECT data_json FROM cases WHERE id LIKE %s ESCAPE '\\' LIMIT 2",
                (escaped,),
            ).fetchall()
        if not rows:
            return None, False
        if len(rows) > 1:
            return None, True
        return json.loads(rows[0]["data_json"]), False


    def get_active_case_for_agent(self, agent_id: int) -> Optional[dict]:
        """Return latest un-reported active case for an agent in Telegram bot."""
        with repository_cursor(self.db, self.storage_dir()) as conn:
            row = conn.execute(
                "SELECT data_json FROM cases WHERE agent_id=%s AND status='assigned' ORDER BY rowid DESC LIMIT 1",
                (int(agent_id),),
            ).fetchone()
        return json.loads(row["data_json"]) if row else None


    def get_cases_today(self) -> list[dict]:
        today = today_str()
        cutoff = (utc_now() - timedelta(days=2)).isoformat()
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(
                "SELECT data_json FROM cases WHERE opened_at >= %s ORDER BY opened_at DESC",
                (cutoff,),
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if chicago_date_str(c.get("opened_at")) == today]


    def get_cases_between(self, start, end) -> list[dict]:
        """Return cases opened in the half-open UTC-aware interval [start, end)."""
        cutoff = (start - timedelta(hours=2)).isoformat()
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(
                "SELECT data_json FROM cases WHERE opened_at >= %s ORDER BY opened_at DESC",
                (cutoff,),
            ).fetchall()
        result = []
        for r in rows:
            case = json.loads(r["data_json"])
            opened = parse_timestamp(case.get("opened_at"))
            if opened and start <= opened < end:
                result.append(case)
        return result


    def get_cases_this_week(self) -> list[dict]:
        start = week_start_str()
        cutoff = (utc_now() - timedelta(days=9)).isoformat()
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(
                "SELECT data_json FROM cases WHERE opened_at >= %s ORDER BY opened_at DESC",
                (cutoff,),
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if chicago_date_str(c.get("opened_at")) >= start]


    def get_all_cases(self) -> list[dict]:
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute("SELECT data_json FROM cases ORDER BY opened_at DESC").fetchall()
        return [json.loads(r["data_json"]) for r in rows]


    def get_workspace_board_cases(self, min_reported_date: str = "2026-10-12") -> list[dict]:
        """Fast indexed read of active reported cases for Case Workspace board."""
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(
                """SELECT data_json FROM cases
                   WHERE status='reported' AND (closed_at IS NULL OR closed_at='')
                   ORDER BY COALESCE(reported_at, opened_at) DESC""",
            ).fetchall()
        result = []
        for r in rows:
            c = json.loads(r["data_json"])
            if (
                self.is_maintenance_report(c)
                and not c.get("board_hidden")
                and (chicago_date_str(c.get("reported_at")) or "") >= min_reported_date
            ):
                result.append(c)
        return result


    def get_untouched_unassigned_cases(self) -> list[dict]:
        with repository_cursor(self.db, self.storage_dir()) as conn:
            rows = conn.execute(
                """SELECT data_json FROM cases
                   WHERE status='open' AND agent_id IS NULL
                     AND assigned_at IS NULL AND closed_at IS NULL
                     AND report_msg_id IS NULL
                   ORDER BY opened_at DESC""",
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if c.get("notes") is None]
