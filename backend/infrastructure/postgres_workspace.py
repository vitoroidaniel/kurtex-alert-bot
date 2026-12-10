"""Native PostgreSQL workspace transactions using the shared transition engine.

Every case write, normalized projection, notification, financial audit and event
commits atomically. Only the verified isolated schema is accepted; the caller
must supply authenticated actors and validated route payloads.
"""
import copy
import hashlib
import json
import re
from psycopg import sql
from backend.core.app_time import utc_now,parse_timestamp
from backend.core.case_snapshot import normalize
from backend.core.test_case_rules import should_auto_move_to_test_lane
from backend.core.board_transitions import _board_undo_snapshot,apply_board_move,update_undo,apply_undo
from backend.core.workspace_case_transitions import write_workspace
from backend.infrastructure.postgres_case_persistence import CasePersistence
from backend.infrastructure.postgres_board_configuration import lock_board, allowed_stages_in_transaction
from backend.infrastructure.postgres_case_children import sync_children
from backend.infrastructure.postgres_case_expenses import FINANCIAL_FIELDS,encoded


def now_iso():
    return utc_now().isoformat()


def is_maintenance_report(case):
    return bool(case.get("status")=="reported" or case.get("report_data") or
                (case.get("unit_number") and case.get("issue_text")))


def workspace_can_edit(case,actor):
    role=str(actor.get("role") or "").strip().lower()
    return bool(actor.get("id") and role in ("agent","manager","admin","super_admin","developer")
                and (role=="developer" or not (case.get("is_test") or case.get("is_testing")))
                and case.get("status") in ("open","assigned","reported") and not case.get("closed_at")
                and is_maintenance_report(case))


def workspace_revision(case):
    return hashlib.sha256(json.dumps(normalize(case),sort_keys=True,default=str).encode()).hexdigest()


def close_record(case):
    if case.get("status")=="done":
        return case
    stamp=now_iso()
    assigned,closed=parse_timestamp(case.get("assigned_at")),parse_timestamp(stamp)
    case.update(closed_at=stamp,updated_at=stamp,status="done",
                resolution_secs=max(0,int((closed-assigned).total_seconds())) if assigned and closed else None)
    return case


class PostgresWorkspaceTransaction:
    def __init__(self,conn,schema,core_schema):
        self.conn=conn
        self.schema=schema
        self.core=core_schema
        self.persistence=CasePersistence(schema,core_schema)
        self.original=None

    def find_request(self,request_id,actor_id):
        if not isinstance(request_id,str) or not 1<=len(request_id)<=160:
            raise ValueError("Invalid request ID")
        self.conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                          (self.schema+":request:"+actor_id+":"+request_id,))
        rows=self.conn.execute(sql.SQL("SELECT data_json FROM {} WHERE workspace_request_id=%s AND created_by_id=%s LIMIT 2 FOR UPDATE")
                               .format(self.persistence.cases),(request_id,actor_id)).fetchall()
        if len(rows)>1:
            raise ValueError("Duplicate historical workspace request identity")
        return json.loads(rows[0]["data_json"]) if rows else None

    def get_case(self,case_id):
        row=self.conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s FOR UPDATE")
                              .format(self.persistence.cases),(case_id,)).fetchone()
        if not row:
            return None
        case=json.loads(row["data_json"])
        if str(case.get("id"))!=case_id:
            raise ValueError("Case identity mismatch")
        self.original=copy.deepcopy(case)
        return case

    def users(self):
        return self.conn.execute(sql.SQL("SELECT id,name,username FROM {}").format(sql.Identifier(self.core,"users"))).fetchall()

    def notify(self,ident,uid,stamp,notification):
        self.conn.execute(sql.SQL("INSERT INTO {} (id,user_key,created_at,seen,data_json) VALUES(%s,%s,%s,0,%s)")
                          .format(sql.Identifier(self.core,"notifications")),(ident,uid,stamp,encoded(notification)))

    def delete_alert(self,case_id):
        self.conn.execute(sql.SQL("DELETE FROM {} WHERE alert_id=%s").format(sql.Identifier(self.core,"active_alerts")),(case_id,))

    def save(self,case,*,create,event_type,actor_id,actor_name):
        before={k:self.original.get(k) for k in FINANCIAL_FIELDS} if self.original else None
        after={k:case.get(k) for k in FINANCIAL_FIELDS}
        self.persistence.save(self.conn,case,create=create,event=event_type,actor_id=actor_id,actor_name=actor_name)
        sync_children(self.conn,self.schema,case)
        if create or before!=after:
            self.conn.execute(sql.SQL("INSERT INTO {} (case_id,event,before_json,after_json,created_at,actor_id,source) "
                                      "VALUES(%s,%s,%s,%s,%s,%s,%s)").format(sql.Identifier(self.schema,"financial_audit")),
                              (str(case["id"]),"insert" if create else "update",encoded(before) if before is not None else None,
                               encoded(after),now_iso(),actor_id,"postgres-workspace"))


class PostgresWorkspace:
    def __init__(self,pg,schema,core_schema,*,enqueue_review=None):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema) or core_schema!="kurtex_core_"+schema.removeprefix("kurtex_domain_"):
            raise ValueError("Only matching isolated case and core schemas are supported")
        self.pg=pg
        self.schema=schema
        self.core_schema=core_schema
        self.enqueue_review=enqueue_review

    def write(self,actor,payload,case_id=None):
        if not actor.get("id") or actor.get("role") not in ("agent","manager","admin","super_admin","developer"):
            raise PermissionError("Authenticated case access required")
        if not isinstance(payload,dict) or (case_id is not None and (not isinstance(case_id,str) or not 1<=len(case_id)<=160)):
            raise ValueError("Invalid case request")
        if case_id is not None and payload.get("action") not in (
                "close","reopen","set_test","rank","note","note_edit","note_delete","note_pin","reassign","move","stage","edit"):
            raise ValueError("Unsupported case operation")
        with self.pg.transaction() as conn:
            lock_board(conn,self.core_schema,shared=True)
            return self._write_locked(conn,actor,payload,case_id)

    def _write_locked(self,conn,actor,payload,case_id):
        stages=allowed_stages_in_transaction(conn,self.core_schema)
        for key in ("stage","board_stage"):
            if key in payload and str(payload[key] or "") not in stages:
                raise ValueError("Workflow lane no longer exists. Refresh and retry.")
        tx=PostgresWorkspaceTransaction(conn,self.schema,self.core_schema)
        case,review=write_workspace(tx,actor,payload,case_id,now_iso=now_iso,is_maintenance_report=is_maintenance_report,
            workspace_can_edit=workspace_can_edit,workspace_revision=workspace_revision,close_record=close_record,
            should_auto_move_to_test_lane=lambda case: "test" in stages and should_auto_move_to_test_lane(case),board_snapshot=_board_undo_snapshot,
            board_move=apply_board_move,board_undo=update_undo)
        if review and self.enqueue_review is not None:
            self.enqueue_review(conn,case)
        return case


    def bulk(self,actor,ids,action,*,target=None,stage=None,priority=None):
        """Commit each selected case atomically, with explicit skipped results."""
        if not actor.get("id") or actor.get("role") not in ("agent","super_admin","developer"):
            raise PermissionError("Authenticated case access required")
        updated=[]; skipped=[]
        for cid in sorted(set(ids)):
            try:
                with self.pg.transaction() as conn:
                    lock_board(conn,self.core_schema,shared=True)
                    tx=PostgresWorkspaceTransaction(conn,self.schema,self.core_schema)
                    case=tx.get_case(cid)
                    if not case:raise LookupError("Case not found.")
                    if action in ("close","reopen"):
                        self._write_locked(conn,actor,{"action":action,"revision":workspace_revision(case)},cid)
                    else:
                        if priority is not None and priority!=str(case.get("priority") or "normal"):
                            case=self._write_locked(conn,actor,{"action":"edit","fields":{"priority":priority},"revision":workspace_revision(case)},cid)
                        if target is not None or stage is not None:
                            payload={"action":"move" if target is not None and stage is not None else "reassign" if target is not None else "stage",
                                     "revision":workspace_revision(case)}
                            if target is not None:payload["target"]=target
                            if stage is not None:payload["stage"]=stage
                            self._write_locked(conn,actor,payload,cid)
                updated.append(cid)
            except (PermissionError,LookupError,ValueError) as exc:
                skipped.append({"id":cid,"reason":str(exc)})
        return {"updated_ids":updated,"updated_count":len(updated),"skipped":skipped}

    def undo(self,actor,case_id,token):
        if not actor.get("id") or actor.get("role") not in ("agent","manager","admin","super_admin","developer"):
            raise PermissionError("You cannot undo this move.")
        with self.pg.transaction() as conn:
            lock_board(conn,self.core_schema,shared=True)
            tx=PostgresWorkspaceTransaction(conn,self.schema,self.core_schema)
            case=tx.get_case(case_id)
            if not case:
                raise LookupError("Case not found.")
            apply_undo(case,actor,token,now_iso(),is_maintenance_report)
            if str(case.get('board_stage') or '') not in allowed_stages_in_transaction(conn,self.core_schema):
                raise ValueError('Workflow lane no longer exists. Refresh and retry.')
            tx.save(case,create=False,event_type="undo_move",actor_id=str(actor["id"]),actor_name=str(actor["name"]))
            return case
