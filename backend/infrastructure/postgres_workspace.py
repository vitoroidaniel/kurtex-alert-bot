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
from backend.infrastructure.postgres_store_connection import StoreConnection
from backend.storage import case_versions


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

    def record_version(self,case,before,actor,now):
        return case_versions.record(StoreConnection.within(self.conn,self.core),case,before,actor,now)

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

    def bulk_user(self, actor, user_id, payload):
        """Explicit selected user-case batch, ownership rechecked under row locks."""
        from backend.infrastructure.postgres_case_reader import PostgresCaseReader
        from backend.infrastructure.postgres_board_management import BoardManagement
        if actor.get("role") not in ("developer","super_admin") or not actor.get("id"):
            raise PermissionError("Only managers and developers can edit user case batches.")
        if not isinstance(payload,dict):raise ValueError("Invalid update payload.")
        ids=payload.get("case_ids")
        if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(not isinstance(x,str) or not 1<=len(x)<=160 for x in ids):
            raise ValueError("Explicitly select between 1 and 100 cases.")
        action=str(payload.get("bulk_action") or "")
        if action not in ("","close","reopen","clear_from_board"):raise ValueError("Invalid bulk action.")
        target=str(payload.get("reassign_to_id") or "")
        if target and target!="unassigned" and (not target.isdecimal() or not 0<int(target)<2**63):raise ValueError("Invalid teammate.")
        stage=payload.get("board_stage")
        priority=payload.get("priority")
        if priority and priority not in ("low","medium","high","normal"):raise ValueError("Invalid priority.")
        shop=payload.get("shop_info")
        if shop is not None and not isinstance(shop,str):raise ValueError("Invalid shop.")
        if not (action or target or stage is not None or priority or shop is not None):raise ValueError("Choose a field or action.")
        updated=[]; skipped=0
        with self.pg.transaction() as conn:
            lock_board(conn,self.core_schema)
            if stage is not None and stage not in allowed_stages_in_transaction(conn,self.core_schema):raise ValueError("Invalid workflow stage.")
            teammate=None
            if target and target!="unassigned":
                teammate=conn.execute(sql.SQL("SELECT id,name,username FROM {} WHERE id=%s").format(sql.Identifier(self.core_schema,"users")),(int(target),)).fetchone()
                if not teammate:raise ValueError("Target agent account not found.")
            for cid in sorted(set(ids)):
                tx=PostgresWorkspaceTransaction(conn,self.schema,self.core_schema)
                c=tx.get_case(cid)
                if not c or str(c.get("agent_id"))!=str(user_id) or not is_maintenance_report(c):
                    skipped+=1;continue
                if actor["role"]!="developer" and (c.get("is_test") or c.get("is_testing") or str(c.get("board_stage","")).lower()=="test"):
                    skipped+=1;continue
                active=PostgresCaseReader.active_board_case(c) is not None
                done=c.get("status")=="done" and not c.get("board_hidden") and any(isinstance(h,dict) and h.get("action")=="close" for h in c.get("workspace_history",[]))
                if action=="reopen":
                    if c.get("status")!="done" and not c.get("board_hidden"):skipped+=1;continue
                elif not active and not (action=="clear_from_board" and done):
                    skipped+=1;continue
                stamp=now_iso()
                if action=="reopen":
                    c.update(status="reported",reported_at=c.get("reported_at") or stamp,closed_at=None,closed_by_id=None,closed_by_name=None,
                        resolution_secs=None,board_hidden=False,reopened_at=stamp,reopened_by_id=actor["id"],reopened_by_name=actor["name"])
                    c.pop("board_hidden_at",None);c.pop("board_hidden_by",None)
                if target=="unassigned":c.update(agent_id=None,agent_name="Unassigned",agent_username="")
                elif teammate:c.update(agent_id=teammate["id"],agent_name=teammate["name"],agent_username=str(teammate["username"] or "").lstrip("@"))
                if stage is not None:c["board_stage"]=stage
                if priority:c["priority"]=priority
                if shop is not None:c["shop_info"]=shop.strip()[:320]
                if action in ("close","clear_from_board"):
                    if c.get("status")!="done":
                        close_record(c);c.update(closed_by_id=actor["id"],closed_by_name=actor["name"])
                        c.setdefault("workspace_history",[]).append(dict(action="close",author=actor["name"],author_id=str(actor["id"]),created_at=stamp,fields=[]))
                    tx.delete_alert(cid)
                    if action=="clear_from_board":c.update(board_hidden=True,board_hidden_at=stamp,board_hidden_by=actor["name"])
                c.pop("_board_move_undo",None)
                c["updated_at"]=stamp
                c.setdefault("workspace_history",[]).append(dict(action="user_bulk_edit",author=actor["name"],author_id=str(actor["id"]),created_at=stamp,bulk_action=action or "edit"))
                tx.save(c,create=False,event_type=action or "updated",actor_id=str(actor["id"]),actor_name=actor["name"])
                updated.append(cid)
            if action=="clear_from_board" and updated:BoardManagement(self)._clean_order(conn,set(updated))
        return dict(updated_ids=updated,updated_count=len(updated),skipped_count=skipped)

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
