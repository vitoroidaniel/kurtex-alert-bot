"""Native bulk and non-destructive board operations."""
import re
from flask import jsonify,request
from backend.infrastructure.postgres_board_management import BoardManagement
from backend.infrastructure.postgres_recovery import Recovery
from api.routes import workspace_history
from backend.core.workspace_history import get_global_workspace_history
from backend.infrastructure.postgres_workspace import is_maintenance_report
from contextlib import contextmanager
from psycopg import sql


def register(app,services,actor_lookup,read_actor,active_agent):
    manager=BoardManagement(services.workspace)

    @contextmanager
    def history_connection():
        with services.workspace.pg.transaction(read_only=True) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            conn.execute(sql.SQL("SET LOCAL search_path TO {}, {}, pg_catalog").format(sql.Identifier(services.workspace.schema),sql.Identifier(services.workspace.core_schema)))
            yield conn
    workspace_history.register(app,read_actor,services.cases.report_candidates,is_maintenance_report,
        lambda **kwargs:get_global_workspace_history(history_connection,placeholder="%s",**kwargs),services.roster.get_all_user_dicts,
        lambda role:"super_admin" if role in ("admin","manager") else role,lambda actor:actor["role"] in ("developer","super_admin"))
    def result(fn,conflict=400):
        try:return jsonify(ok=True,**fn())
        except PermissionError as exc:return jsonify(error=str(exc)),403
        except LookupError as exc:return jsonify(error=str(exc)),404
        except ValueError as exc:return jsonify(error=str(exc)),conflict

    @app.post("/api/workspace/cases/bulk")
    def api_native_workspace_bulk():
        actor,error=actor_lookup()
        if error:return error
        data=request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify(error="Invalid bulk payload."),400
        ids=data.get("case_ids")
        if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(not isinstance(cid,str) or not 1<=len(cid)<=160 for cid in ids):
            return jsonify(error="Select 1 to 100 valid cases."),400
        action=data.get("action","update")
        if action not in ("update","close","reopen"):return jsonify(error="Invalid bulk action."),400
        target=stage=priority=None
        if action=="update":
            if data.get("agent_id"):
                target=active_agent(data["agent_id"])
                if not target:return jsonify(error="Choose an active agent."),400
            if "board_stage" in data and data["board_stage"] is not None:
                stage=data["board_stage"]
                if not isinstance(stage,str) or stage not in services.board_configuration.allowed_stages():return jsonify(error="Invalid workflow stage."),400
            if data.get("priority"):
                priority=data["priority"]
                if priority not in ("low","normal","medium","high"):return jsonify(error="Invalid priority."),400
            if target is None and stage is None and priority is None:return jsonify(error="Choose an update."),400
        return result(lambda:services.workspace.bulk(actor,ids,action,target=target,stage=stage,priority=priority))

    @app.delete("/api/workspace/cases/<case_id>")
    def api_native_workspace_remove(case_id):
        actor,error=actor_lookup()
        if error:return error
        data=request.get_json(silent=True)
        if not isinstance(data,dict) or data.get("confirm") is not True or not isinstance(data.get("revision"),str):
            return jsonify(error="Confirm deletion and reload the case."),400
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}",case_id):return jsonify(error="Invalid case ID."),400
        if data.get("mode")=="permanent":
            return result(lambda:Recovery(services.workspace).archive(actor,case_id,data["revision"]),409)
        if data.get("mode")!="board":return jsonify(error="Invalid deletion option."),400
        return result(lambda:manager.remove(actor,case_id,data["revision"]),409)

    def all_cases(hide):
        actor,error=actor_lookup()
        if error:return error
        data=request.get_json(silent=True)
        if not isinstance(data,dict) or data.get("confirm") is not True:return jsonify(error="Confirmation required."),400
        return result(lambda:manager.all(actor,hide=hide,scope=data.get("scope","active")))

    @app.post("/api/workspace/board/close-all")
    def api_native_workspace_close_all():return all_cases(False)

    @app.post("/api/workspace/board/clear")
    def api_native_workspace_clear():return all_cases(True)
