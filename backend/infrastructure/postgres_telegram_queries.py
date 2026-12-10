"""Indexed native Telegram case query contracts; no legacy storage import."""
from __future__ import annotations
import json
import re
from datetime import timedelta
from typing import Optional
from psycopg import sql
from backend.core.app_time import today_str,utc_now,chicago_date_str,parse_timestamp,week_start_str

class PostgresTelegramQueries:
    today_str=staticmethod(today_str)
    utc_now=staticmethod(utc_now)
    chicago_date_str=staticmethod(chicago_date_str)
    parse_timestamp=staticmethod(parse_timestamp)
    week_start_str=staticmethod(week_start_str)

    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema):
            raise ValueError("Verified case schema required")
        self.pg=pg
        self.table=sql.Identifier(schema,"cases")

    def _query(self,statement):
        return sql.SQL(statement).format(self.table)

    def get_cases_for_agent_today(self, agent_id: int) -> list[dict]:
        today = self.today_str()
        cutoff = (self.utc_now() - timedelta(days=2)).isoformat()
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(
                self._query("SELECT data_json FROM {} WHERE agent_id=%s AND assigned_at IS NOT NULL AND assigned_at >= %s ORDER BY assigned_at DESC"),
                (int(agent_id), cutoff),
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if self.chicago_date_str(c.get("assigned_at")) == today]

    def get_all_cases_for_agent(self, agent_id: int) -> list[dict]:
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(
                self._query("SELECT data_json FROM {} WHERE agent_id=%s ORDER BY opened_at DESC"),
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
        sql = "SELECT data_json FROM {} WHERE agent_id=%s AND status='assigned' ORDER BY opened_at DESC"
        params: list = [int(agent_id)]
        if limit is not None:
            sql += " LIMIT %s OFFSET %s"
            params.extend([int(limit), max(0, int(offset))])
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(self._query(sql), params).fetchall()
        return [json.loads(r["data_json"]) for r in rows]

    def count_active_cases_for_agent(self, agent_id: int) -> dict[str, int]:
        """Return Telegram bot active case counts (reported cases live only on Live Board)."""
        with self.pg.transaction(read_only=True) as conn:
            row = conn.execute(
                self._query("SELECT COUNT(*) AS cnt FROM {} WHERE agent_id=%s AND status='assigned'"),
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
        per_page = max(1, min(100,int(per_page)))
        with self.pg.transaction(read_only=True) as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            row = conn.execute(
                self._query("SELECT COUNT(*) AS cnt FROM {} WHERE agent_id=%s AND status='assigned'"),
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
                self._query("SELECT data_json FROM {} WHERE agent_id=%s AND status='assigned' ORDER BY opened_at DESC LIMIT %s OFFSET %s"),
                [int(agent_id), per_page, offset],
            ).fetchall()
        return counts, flt, total_pages, clamped_page, [json.loads(r["data_json"]) for r in batch_rows]

    def get_active_case_for_agent(self, agent_id: int) -> Optional[dict]:
        """Return latest un-reported active case for an agent in Telegram bot."""
        with self.pg.transaction(read_only=True) as conn:
            row = conn.execute(
                self._query("SELECT data_json FROM {} WHERE agent_id=%s AND status='assigned' ORDER BY opened_at DESC,id DESC LIMIT 1"),
                (int(agent_id),),
            ).fetchone()
        return json.loads(row["data_json"]) if row else None

    def get_cases_today(self) -> list[dict]:
        today = self.today_str()
        cutoff = (self.utc_now() - timedelta(days=2)).isoformat()
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(
                self._query("SELECT data_json FROM {} WHERE opened_at >= %s ORDER BY opened_at DESC"),
                (cutoff,),
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if self.chicago_date_str(c.get("opened_at")) == today]

    def get_cases_between(self, start, end) -> list[dict]:
        """Return cases opened in the half-open UTC-aware interval [start, end)."""
        cutoff = (start - timedelta(hours=2)).isoformat()
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(
                self._query("SELECT data_json FROM {} WHERE opened_at >= %s AND opened_at < %s ORDER BY opened_at DESC"),
                (cutoff,(end+timedelta(hours=2)).isoformat()),
            ).fetchall()
        result = []
        for r in rows:
            case = json.loads(r["data_json"])
            opened = self.parse_timestamp(case.get("opened_at"))
            if opened and start <= opened < end:
                result.append(case)
        return result

    def get_cases_this_week(self) -> list[dict]:
        start = self.week_start_str()
        cutoff = (self.utc_now() - timedelta(days=9)).isoformat()
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(
                self._query("SELECT data_json FROM {} WHERE opened_at >= %s ORDER BY opened_at DESC"),
                (cutoff,),
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if self.chicago_date_str(c.get("opened_at")) >= start]

    def get_untouched_unassigned_cases(self) -> list[dict]:
        with self.pg.transaction(read_only=True) as conn:
            rows = conn.execute(
                self._query("""SELECT data_json FROM {}
                   WHERE status='open' AND agent_id IS NULL
                     AND assigned_at IS NULL AND closed_at IS NULL
                     AND report_msg_id IS NULL
                   ORDER BY opened_at DESC"""),
            ).fetchall()
        return [c for c in (json.loads(r["data_json"]) for r in rows) if c.get("notes") is None]
