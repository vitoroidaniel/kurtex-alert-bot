"""Non-destructive Live Board management using native case transactions."""
import json
from psycopg import sql
from backend.infrastructure.postgres_case_reader import PostgresCaseReader
from backend.infrastructure.postgres_workspace import close_record,is_maintenance_report,workspace_revision,now_iso
from backend.infrastructure.postgres_case_persistence import CasePersistence
from backend.infrastructure.postgres_board_configuration import lock_board,ORDER


class BoardManagement:
    def __init__(self,workspace):
        self.pg=workspace.pg
        self.core=workspace.core_schema
        self.persistence=CasePersistence(workspace.schema,self.core)
        self.state=sql.Identifier(self.core,"kv_state")
        self.alerts=sql.Identifier(self.core,"active_alerts")

    def _clean_order(self,conn,ids):
        row=conn.execute(sql.SQL("SELECT version,data_json FROM {} WHERE key=%s FOR UPDATE").format(self.state),(ORDER,)).fetchone()
        if not row:return
        groups=json.loads(row["data_json"])
        if not isinstance(groups,dict) or any(not isinstance(v,list) for v in groups.values()):
            raise ValueError("Invalid board order; repair before clearing.")
        cleaned={k:[cid for cid in group if cid not in ids] for k,group in groups.items()}
        if groups!=cleaned:
            conn.execute(sql.SQL("UPDATE {} SET version=version+1,data_json=%s WHERE key=%s").format(self.state),(json.dumps(cleaned),ORDER))

    def _change(self,conn,case,actor,*,hide,scope):
        cid=str(case["id"])
        stamp=now_iso()
        if case.get("status")!="done":
            close_record(case)
            case.update(closed_by_id=actor["id"],closed_by_name=actor["name"])
        action="board_cleared" if hide else "close"
        if hide:case.update(board_hidden=True,board_hidden_at=stamp,board_hidden_by=actor["name"])
        case.pop("_board_move_undo",None)
        case["updated_at"]=stamp
        case.setdefault("workspace_history",[]).append({"action":action,"author":actor["name"],"author_id":str(actor["id"]),
            "author_role":actor["role"],"scope":scope,"created_at":stamp,"fields":[]})
        self.persistence.save(conn,case,event=action,actor_id=actor["id"],actor_name=actor["name"])
        conn.execute(sql.SQL("DELETE FROM {} WHERE alert_id=%s").format(self.alerts),(cid,))
        return cid

    def remove(self,actor,cid,revision):
        if not actor.get("id") or actor["role"] not in ("developer","super_admin","agent"):raise PermissionError("Access denied.")
        with self.pg.transaction() as conn:
            lock_board(conn,self.core)
            row=conn.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s FOR UPDATE").format(self.persistence.cases),(cid,)).fetchone()
            if not row:raise LookupError("Case not found.")
            case=json.loads(row["data_json"])
            if str(case.get("id"))!=cid or not is_maintenance_report(case):raise ValueError("Invalid maintenance case.")
            if (case.get("is_test") or case.get("is_testing")) and actor["role"]!="developer":raise PermissionError("Test case is read-only.")
            if revision!=workspace_revision(case):raise ValueError("This report changed. Review it again before deleting.")
            if not case.get("board_hidden"):
                self._change(conn,case,actor,hide=True,scope="single")
                self._clean_order(conn,{cid})
            return {"case_id":cid,"mode":"board","preserved_in_db":True,"file_cleanup_pending":False}

    def all(self,actor,*,hide,scope):
        role=actor.get("role")
        if not actor.get("id") or role not in ("developer","super_admin") or (hide and role!="developer"):
            raise PermissionError("Insufficient board management permissions.")
        if scope not in (("active","test_only","active_and_done") if hide else ("active","test_only")):
            raise ValueError("Invalid board scope.")
        changed=[];skipped=0
        with self.pg.transaction() as conn:
            lock_board(conn,self.core)
            rows=conn.execute(sql.SQL("SELECT id,data_json FROM {} WHERE status IN ('reported','done') ORDER BY id FOR UPDATE").format(self.persistence.cases)).fetchall()
            for row in rows:
                case=json.loads(row["data_json"])
                if str(case.get("id"))!=row["id"]:raise ValueError("Invalid case identity.")
                if case.get("board_hidden") or not is_maintenance_report(case):continue
                active=PostgresCaseReader.active_board_case(case) is not None
                done=case.get("status")=="done" and any(isinstance(h,dict) and h.get("action")=="close" for h in case.get("workspace_history") or [])
                test=bool(case.get("is_test") or case.get("is_testing"))
                test_card=test or str(case.get("board_stage") or "").lower()=="test"
                if scope=="active_and_done":
                    if not (active or done):continue
                elif not active or (scope=="test_only" and not test_card):continue
                if test and role!="developer":
                    skipped+=1;continue
                changed.append(self._change(conn,case,actor,hide=hide,scope=scope))
            if hide and changed:self._clean_order(conn,set(changed))
        return ({"deleted_ids":changed,"deleted_count":len(changed),"preserved_in_db":True,"scope":scope} if hide else
                {"closed_ids":changed,"closed_count":len(changed),"skipped_count":skipped,"scope":scope})
