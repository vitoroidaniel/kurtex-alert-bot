"""Read repository for PostgreSQL case-domain rehearsal tables.

Not wired into production Flask routes. It returns the same canonical JSON as
SQLite; writes and authorization remain in the current application until parity.
"""
import json
import re
from datetime import date
from threading import Lock
from backend.core.app_time import chicago_date_str
from backend.core.case_snapshot import normalize
from psycopg import sql

class PostgresCaseReader:
    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema):
            raise ValueError("Only verified rehearsal schemas are supported")
        self.pg=pg
        self.cases=sql.Identifier(schema,"cases")
        self.notes=sql.Identifier(schema,"case_notes")
        self.attachments=sql.Identifier(schema,"case_attachments")
        self.events=sql.Identifier(schema,"case_events")
        self.meta=sql.Identifier("kurtex_core_"+schema.removeprefix("kurtex_domain_"),"meta")
        self._known={}
        self._first_load=Lock()

    def get(self,case_id):
        if not isinstance(case_id,str) or not 1<=len(case_id)<=160:raise ValueError("Invalid case id")
        with self.pg.transaction(read_only=True) as c:
            row=c.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s").format(self.cases),(case_id,)).fetchone()
            return json.loads(row["data_json"]) if row else None

    def get_case_or_prefix(self, case_id):
        """Resolve the exact ID first, then accept only a unique literal prefix."""
        if not isinstance(case_id, str):
            return None, False
        case_id = case_id.strip()
        if not 1 <= len(case_id) <= 160 or "\x00" in case_id:
            return None, False

        escaped = case_id.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            exact = conn.execute(
                sql.SQL("SELECT data_json FROM {} WHERE id=%s").format(self.cases), (case_id,),
            ).fetchone()
            if exact:
                return json.loads(exact["data_json"]), False
            rows = conn.execute(
                sql.SQL("""
                    SELECT data_json FROM {}
                    WHERE lower(id COLLATE "C") LIKE lower(%s COLLATE "C") ESCAPE '!'
                    LIMIT 2
                """).format(self.cases),
                (escaped + "%",),
            ).fetchall()
        if len(rows) != 1:
            return None, len(rows) > 1
        return json.loads(rows[0]["data_json"]), False

    def page(self,*,after=None,limit=50,status=None):
        if type(limit)!=int or not 1<=limit<=100:raise ValueError("Invalid limit")
        if after is not None and (not isinstance(after,str) or len(after)>160):raise ValueError("Invalid cursor")
        if status is not None and (not isinstance(status,str) or len(status)>32):raise ValueError("Invalid status")
        filters=[];params=[]
        if after is not None:
            filters.append(sql.SQL('id COLLATE "C" > %s'));params.append(after)
        if status is not None:
            filters.append(sql.SQL("status=%s"));params.append(status)
        where=sql.SQL(" WHERE ")+sql.SQL(" AND ").join(filters) if filters else sql.SQL("")
        params.append(limit+1)
        query=sql.SQL('SELECT id,data_json FROM {}{} ORDER BY id COLLATE "C" LIMIT %s').format(self.cases,where)
        with self.pg.transaction(read_only=True) as c:
            rows=c.execute(query,params).fetchall()
        return {"cases":[json.loads(r["data_json"]) for r in rows[:limit]],
                "next_cursor":rows[limit-1]["id"] if len(rows)>limit else None}

    def history_page(self,*,kind,status,include_test,offset,limit):
        """SQL count and page in one snapshot, without decoding off-page cases.

        This fast path is limited to plain status filters. Canonical JSON flags
        remain authoritative rather than inferring hidden/test from lane names.
        """
        if kind not in ("all","active","missed","workspace_closed","testing") or type(offset)!=int or offset<0 or type(limit)!=int or not 1<=limit<=500:
            raise ValueError("Invalid history page")
        # Python truthiness for the historical JSON flag values.
        def truth(key):
            return sql.SQL("coalesce(data_json::jsonb->{} NOT IN ('null'::jsonb,'false'::jsonb,'0'::jsonb,'\"\"'::jsonb,'[]'::jsonb,'{{}}'::jsonb),false)").format(sql.Literal(key))
        test=sql.SQL("({} OR {})").format(truth("is_test"),truth("is_testing"))
        predicates=[];args=[]
        if kind=="testing":predicates.append(test)
        elif not (include_test and kind=="workspace_closed"):predicates.append(sql.SQL("NOT {}").format(test))
        if kind=="active":predicates.append(sql.SQL("coalesce(nullif(status,''),'open') IN ('open','assigned','reported')"))
        if kind=="missed":predicates.append(sql.SQL("status='missed'"))
        if kind=="workspace_closed":
            predicates.extend([sql.SQL("status='done'"),sql.SQL("NOT {}").format(truth("board_hidden")),
                sql.SQL("EXISTS(SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(data_json::jsonb->'workspace_history')='array' THEN data_json::jsonb->'workspace_history' ELSE '[]'::jsonb END) h WHERE h->>'action'='close')")])
        if status:
            # Every list shows "assigned" as Open: somebody has it, the report is still missing.
            predicates.append(sql.SQL("lower(coalesce(nullif(status,''),'open'))=ANY(%s)"));args.append(["open","assigned"] if status=="open" else [status])
        where=sql.SQL(" AND ").join(predicates) if predicates else sql.SQL("TRUE")
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            total=conn.execute(sql.SQL("SELECT count(*) AS n FROM {} WHERE {}").format(self.cases,where),args).fetchone()["n"]
            rows=conn.execute(sql.SQL('SELECT data_json FROM {} WHERE {} ORDER BY coalesce(opened_at,\'\') COLLATE "C" DESC,id LIMIT %s OFFSET %s').format(self.cases,where),[*args,limit,min(offset,2**63-1)]).fetchall() if offset<total else []
        return {"cases":[normalize(json.loads(r["data_json"])) for r in rows],"total":total}

    def agent_cases(self,agent_id,status,limit):
        if type(agent_id)!=int or not 0<agent_id<2**63 or type(limit)!=int or not 1<=limit<=500:raise ValueError("Invalid agent query")
        where=sql.SQL("agent_id=%s");args=[agent_id]
        if status=="active":where+=sql.SQL(" AND status IN ('assigned','reported')")
        elif status in ("assigned","reported","done"):where+=sql.SQL(" AND status=%s");args.append(status)
        with self.pg.transaction(read_only=True) as conn:
            rows=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE {} ORDER BY opened_at DESC NULLS LAST,id LIMIT %s").format(self.cases,where),[*args,limit]).fetchall()
        return [normalize(json.loads(r["data_json"])) for r in rows]

    def team_case_candidates(self, agent_id):
        """Use the indexed assignee projection; do not hydrate other agents' histories."""
        if type(agent_id) is not int or not 0<agent_id<2**63:raise ValueError("Invalid agent query")
        with self.pg.transaction(read_only=True) as conn:
            rows=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE agent_id=%s ORDER BY opened_at DESC NULLS LAST,id").format(self.cases),(agent_id,)).fetchall()
        return [normalize(json.loads(row["data_json"])) for row in rows]

    def export_cases(self):
        """Canonical records for lossless CSV export, not display projections."""
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            return [json.loads(row["data_json"]) for row in conn.execute(sql.SQL("SELECT data_json FROM {} ORDER BY opened_at DESC NULLS LAST,id").format(self.cases))]

    def report_candidates(self, lower=None, upper=None):
        """Prefilter common ISO timestamps before applying exact Chicago dates.

        The broad window accommodates UTC offsets. Keep atypical historical
        timestamp forms available for the shared date parser.
        """
        if not lower and not upper:
            return self._all()
        date_filters = []
        params = []
        if lower:
            first = date.fromisoformat(lower)
            earliest = max(date.min.toordinal(), first.toordinal() - 2)
            date_filters.append(sql.SQL("opened_at >= %s"))
            params.append(date.fromordinal(earliest).isoformat())
        if upper:
            last = date.fromisoformat(upper)
            end = last.toordinal() + 3
            if end <= date.max.toordinal():
                date_filters.append(sql.SQL("opened_at < %s"))
                params.append(date.fromordinal(end).isoformat())
        where = sql.SQL("")
        if date_filters:
            where = sql.SQL(" WHERE ({}) OR opened_at !~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}'").format(
                sql.SQL(" AND ").join(date_filters),
            )
        query = sql.SQL("SELECT data_json FROM {}{} ORDER BY opened_at DESC NULLS LAST, id").format(self.cases, where)
        with self.pg.transaction(read_only=True) as conn:
            return [normalize(json.loads(row["data_json"])) for row in conn.execute(query, params)]

    def _all(self):
        """All cases. Only those that changed since the last request are read and parsed again.

        PostgreSQL gives every new version of a row another (xmin, ctid), so no writer has to
        announce its change. The caller gets its own dictionaries, but shares the values in them.
        """
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            stamps = [(row["id"], (row["xmin"], row["ctid"])) for row in conn.execute(sql.SQL(
                "SELECT id,xmin::text AS xmin,ctid::text AS ctid FROM {} ORDER BY opened_at DESC NULLS LAST, id").format(self.cases))]

            def load(known, *, all_of_them=False):
                # Everything below uses the same earlier state; another request may replace self._known meanwhile.
                changed = [case_id for case_id, stamp in stamps if known.get(case_id, (None,))[0] != stamp]
                if len(changed) > 500 and not all_of_them:
                    return None
                rows = conn.execute(sql.SQL("SELECT id,data_json FROM {} WHERE id=ANY(%s)").format(self.cases), (changed,)) if changed else ()
                fresh = {row["id"]: normalize(json.loads(row["data_json"])) for row in rows}
                self._known = current = {case_id: (stamp, fresh[case_id] if case_id in fresh else known[case_id][1]) for case_id, stamp in stamps}
                return current

            current = load(self._known)
            if current is None:  # after a start: one request reads everything, the others wait for it
                with self._first_load:
                    current = load(self._known, all_of_them=True)
        return [dict(case) for _, case in current.values()]

    def related(self,case_id,limit=100):
        if not isinstance(case_id,str) or not 1<=len(case_id)<=160 or type(limit)!=int or not 1<=limit<=100:
            raise ValueError("Invalid related record request")
        with self.pg.transaction(read_only=True) as c:
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            result={}
            for key,table in (("notes",self.notes),("attachments",self.attachments)):
                rows=c.execute(sql.SQL('SELECT * FROM {} WHERE case_id=%s ORDER BY id COLLATE "C" LIMIT %s').format(table),(case_id,limit+1)).fetchall()
                result[key]=rows[:limit]
                result[key+"_truncated"]=len(rows)>limit
            return result

    @staticmethod
    def active_board_case(raw):
        case=normalize(raw)
        return case if (case.get("status")=="reported" and not case.get("board_hidden")
                        and not case.get("closed_at")
                        and chicago_date_str(case.get("reported_at")) >= "2026-10-12") else None

    def _board_watermark(self,conn,actor_id,role):
        import hashlib
        row=conn.execute(sql.SQL("SELECT value FROM {} WHERE key='cases_version'").format(self.meta)).fetchone()
        version=hashlib.blake2s(f"{row['value'] if row else '0'}:{actor_id}:{role}".encode(),digest_size=12).hexdigest()
        latest=conn.execute(sql.SQL("SELECT coalesce(max(id),0) AS n FROM {}").format(self.events)).fetchone()["n"]
        return {"version":version,"cursor":latest}

    def board_watermark(self,actor_id,role):
        """Cheap, consistent reconnect hint; PostgreSQL is the authority."""
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            return self._board_watermark(conn,actor_id,role)

    def board_snapshot(self,actor_id,role,*,since="",cursor=None):
        """One snapshot for case version, event cursor and case contents.

        Filter by indexed status before decoding JSON. Use the exact Chicago
        date and visibility rules for historical compatibility. Never advance
        the cursor beyond the data read in this transaction.
        """
        with self.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            watermark=self._board_watermark(conn,actor_id,role)
            version,latest=watermark["version"],watermark["cursor"]
            if since==version and (cursor is None or cursor==latest):
                return {"unchanged":True,"version":version,"cursor":latest}
            if isinstance(cursor,int) and 0<cursor<latest:
                events=conn.execute(sql.SQL("SELECT id,case_id FROM {} WHERE id>%s ORDER BY id LIMIT 81")
                                    .format(self.events),(cursor,)).fetchall()
                if 0<len(events)<=80:
                    ids=list(dict.fromkeys(str(e["case_id"]) for e in events))
                    rows=conn.execute(sql.SQL("SELECT id,data_json FROM {} WHERE id=ANY(%s)").format(self.cases),(ids,)).fetchall()
                    upserted={}
                    for row in rows:
                        case=self.active_board_case(json.loads(row["data_json"]))
                        if case is not None:
                            upserted[row["id"]]=case
                    return {"unchanged":False,"delta":True,"version":version,"cursor":events[-1]["id"],
                            "upserted":list(upserted.values()),"removed_ids":[cid for cid in ids if cid not in upserted]}
            rows=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE status='reported'").format(self.cases)).fetchall()
            cases=[case for row in rows if (case:=self.active_board_case(json.loads(row["data_json"]))) is not None]
            cases.sort(key=lambda c:c.get("reported_at") or c.get("opened_at") or "",reverse=True)
            return {"unchanged":False,"version":version,"cursor":latest,"cases":cases,"total":len(cases),"has_more":False}
