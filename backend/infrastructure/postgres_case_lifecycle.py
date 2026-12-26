"""Native PostgreSQL Telegram case lifecycle on isolated migrated schemas.

No Telegram network calls, synthetic cases, file deletion or application fallback.
Authorization and side-effect scheduling belong to the invoking service.
"""
import json
import re
from psycopg import sql
from backend.core.app_time import utc_now, parse_timestamp, chicago_date_str
from backend.core.maintenance_report import apply_report
from backend.core.test_case_rules import TEST_LANE_STAGE, should_auto_move_to_test_lane
from backend.infrastructure.postgres_case_persistence import CasePersistence
from backend.infrastructure.postgres_board_configuration import lock_board, allowed_stages_in_transaction


def now_iso():
    return utc_now().isoformat()


class PostgresCaseLifecycle:
    def __init__(self,pg,schema,core_schema,*,is_maintenance_report):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated rehearsal schemas are supported")
        if core_schema!="kurtex_core_"+schema.removeprefix("kurtex_domain_"):
            raise ValueError("Case and core schemas must belong to the same import")
        self.pg=pg
        self.core_schema=core_schema
        self.persistence=CasePersistence(schema,core_schema)
        self.cases=self.persistence.cases
        self.alerts=sql.Identifier(core_schema,"active_alerts")
        self.is_maintenance_report=is_maintenance_report

    def _get(self,conn,case_id,lock=False):
        if not isinstance(case_id,str) or not 1<=len(case_id)<=160:
            raise ValueError("Invalid case ID")
        row=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s"+(" FOR UPDATE" if lock else ""))
                         .format(self.cases),(case_id,)).fetchone()
        case=json.loads(row["data_json"]) if row else None
        if case is not None and str(case.get("id"))!=case_id:
            raise ValueError("Case identity mismatch")
        return case

    def get_case(self,case_id):
        with self.pg.transaction(read_only=True) as conn:
            return self._get(conn,case_id)

    def create_case(self,case_id,driver_name,driver_username,group_name,description,*,alert_record=None):
        if not isinstance(case_id,str) or not 1<=len(case_id)<=160:
            raise ValueError("Invalid case ID")
        case={"id":case_id,"driver_name":driver_name,"driver_username":driver_username,
              "group_name":group_name,"description":description,"opened_at":now_iso(),
              "assigned_at":None,"closed_at":None,"agent_id":None,"agent_name":None,
              "agent_username":None,"board_stage":"","status":"open","notes":None,"report_msg_id":None}
        with self.pg.transaction() as conn:
            lock_board(conn,self.core_schema,shared=True)
            if TEST_LANE_STAGE in allowed_stages_in_transaction(conn,self.core_schema) and should_auto_move_to_test_lane(case):
                case["board_stage"]=TEST_LANE_STAGE
            # Serialize retries by case ID, including the case's initial insertion.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("case:"+case_id,))
            existing=self._get(conn,case_id,True)
            if existing and alert_record is not None:
                return None
            if existing:
                if any(existing.get(k)!=case[k] for k in ("driver_name","driver_username","group_name","description")):
                    raise ValueError("Case ID already exists with different source fields")
                return existing
            self.persistence.save(conn,case,create=True,event="create")
            if alert_record is not None:
                from backend.infrastructure.postgres_active_alerts import PostgresActiveAlerts
                queue=PostgresActiveAlerts(self.pg,self.core_schema.removeprefix("kurtex_core_"))
                queue._store(conn,case_id,alert_record)
        return case

    def assign_case(self,case_id,agent_id,agent_name,agent_username,allow_reassign=False):
        with self.pg.transaction() as conn:
            case=self._get(conn,case_id,True)
            if not case or case.get("status")=="done" or case.get("closed_at"):
                return None
            previous=case.get("agent_id")
            if previous is not None and not allow_reassign:
                return None
            stamp=now_iso()
            opened,assigned=parse_timestamp(case.get("opened_at")),parse_timestamp(stamp)
            case.update(assigned_at=stamp,agent_id=int(agent_id),agent_name=agent_name,
                        agent_username=agent_username,status="assigned",
                        response_secs=int((assigned-opened).total_seconds()) if opened and assigned else None,
                        reassigned=previous is not None)
            self.persistence.save(conn,case,event="reassign" if previous is not None else "assign",
                                  actor_id=agent_id,actor_name=agent_name)
            return case

    def report_case(self,case_id,notes="case reported"):
        with self.pg.transaction() as conn:
            case=self._get(conn,case_id,True)
            if not case or case.get("status")=="done" or case.get("closed_at"):
                return case
            stamp=now_iso()
            case.update(status="reported",notes=notes,reported_at=stamp,updated_at=stamp)
            self.persistence.save(conn,case,event="bot_report")
            return case

    def save_maintenance_report(self, case_id, data, report_text, media, *, delivery_receipt=None):
        with self.pg.transaction() as conn:
            case = self._get(conn, case_id, True)
            if not case:
                return None
            if apply_report(case, data, report_text, media, now_iso(), delivery_receipt=delivery_receipt):
                self.persistence.save(conn, case, event="bot_report")
            return case

    def queue_miniapp_report(self,case_id,actor,data,report_text,queue):
        """Save report and enqueue text delivery in a single transaction."""
        import hashlib
        from backend.infrastructure.postgres_case_expenses import encoded
        if queue.pg is not self.pg:raise ValueError("Queue must share the case transaction provider")
        payload={"case_id":case_id,"actor_id":str(actor["id"]),"report":data,"text":report_text}
        key="telegram-report:"+hashlib.sha256(encoded(payload).encode()).hexdigest()
        with self.pg.transaction() as conn:
            lock_board(conn,self.core_schema,shared=True)
            case=self._get(conn,case_id,True)
            if not case or case.get("status") not in ("assigned","reported") or case.get("closed_at") or case.get("board_hidden"):
                raise LookupError("Case is no longer active.")
            if str(case.get("agent_id"))!=str(actor["id"]) or (case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer":
                raise PermissionError("Only the assigned agent can submit this report.")
            # In the current validation phase, delivery is queued rather than sent.
            # The future sender must handle ambiguous external delivery explicitly.
            if not queue.enqueue(conn,key,"telegram:report",payload,max_attempts=1):
                return {"duplicate":True,"job_id":key}
            old_media=list(case.get("media") or [])
            apply_report(case,data,report_text,old_media,now_iso())
            if case.get("board_stage")==TEST_LANE_STAGE and TEST_LANE_STAGE not in allowed_stages_in_transaction(conn,self.core_schema):
                case["board_stage"]=""
            self.persistence.save(conn,case,event="bot_report",actor_id=actor["id"],actor_name=actor["name"])
            return {"duplicate":False,"job_id":key}

    def remove_telegram_media(self,case_id,index,actor,revision):
        from backend.infrastructure.postgres_workspace import workspace_revision
        with self.pg.transaction() as conn:
            case=self._get(conn,case_id,True)
            if not case or not self.is_maintenance_report(case):raise LookupError("Case not found.")
            if (case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer":
                raise PermissionError("Test case is read-only.")
            if actor["role"] not in ("developer","super_admin") and str(case.get("agent_id"))!=str(actor["id"]):
                raise PermissionError("You cannot manage this case.")
            if revision!=workspace_revision(case):raise ValueError("Case changed; reload before removing media.")
            items=case.get("media") or []
            if not isinstance(items,list) or not 0<=index<len(items):raise LookupError("Media not found.")
            items.pop(index)
            case["media"]=items
            case["updated_at"]=now_iso()
            case.setdefault("workspace_history",[]).append({"action":"telegram_attachment_removed","author":actor["name"],
                "author_id":str(actor["id"]),"created_at":case["updated_at"]})
            self.persistence.save(conn,case,event="telegram_attachment_removed",actor_id=actor["id"],actor_name=actor["name"])

    def close_case(self,case_id,notes=None,*,replaced_parts=None,parts_replaced=None,closed_by_id=None,closed_by_name=None):
        with self.pg.transaction() as conn:
            case=self._get(conn,case_id,True)
            if not case or case.get("status")=="done" or case.get("telegram_closed_at"):
                return case
            active=(self.is_maintenance_report(case) and not case.get("board_hidden") and
                    case.get("status")=="reported" and not case.get("closed_at") and
                    (chicago_date_str(case.get("reported_at")) or "")>="2026-10-12")
            if active and closed_by_id is not None and str(case.get("agent_id"))!=str(closed_by_id):
                raise PermissionError("Only the assigned agent can close this report in Telegram.")
            if parts_replaced is not None:
                numbers=[str(p).strip() for p in replaced_parts or []]
                if len(numbers)>20 or any(not n or len(n)>80 for n in numbers):
                    raise ValueError("Invalid replacement part numbers")
                case.update(parts_replaced=bool(parts_replaced),replaced_parts=numbers if parts_replaced else [],
                            parts_recorded_at=now_iso())
                case["replaced_part_numbers"]=", ".join(case["replaced_parts"])
            aid=closed_by_id if closed_by_id is not None else case.get("agent_id")
            name=str(closed_by_name or case.get("agent_name") or "Telegram Bot").strip()
            stamp=now_iso()
            if active:
                case.update(telegram_closed_at=stamp,telegram_closed_by_id=aid,telegram_closed_by_name=name,updated_at=stamp)
            else:
                assigned,closed=parse_timestamp(case.get("assigned_at")),parse_timestamp(stamp)
                case.update(closed_at=stamp,updated_at=stamp,status="done",
                            resolution_secs=max(0,int((closed-assigned).total_seconds())) if assigned and closed else None)
                if notes is not None:
                    case["notes"]=notes
                if not case.get("closed_by_id") and aid is not None:
                    case["closed_by_id"]=aid
                if not case.get("closed_by_name"):
                    case["closed_by_name"]=name
            self.persistence.save(conn,case,event="telegram_close" if active else "close",actor_id=aid,actor_name=name)
            conn.execute(sql.SQL("DELETE FROM {} WHERE alert_id=%s").format(self.alerts),(case_id,))
            return case

    def mark_missed(self,case_id):
        with self.pg.transaction() as conn:
            case=self._get(conn,case_id,True)
            if case and case.get("status")=="open" and case.get("agent_id") is None:
                case.update(status="missed",updated_at=now_iso())
                self.persistence.save(conn,case,event="missed")

    def set_report_msg_id(self,case_id,msg_id):
        with self.pg.transaction() as conn:
            case=self._get(conn,case_id,True)
            if case and case.get("report_msg_id")!=msg_id:
                case["report_msg_id"]=int(msg_id)
                self.persistence.save(conn,case,event="report_message")
