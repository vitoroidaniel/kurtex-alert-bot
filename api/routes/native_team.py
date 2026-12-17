"""Native team and permission HTTP endpoints using existing frontend URLs."""
from collections import Counter
from flask import g,jsonify,request
from backend.core.role_policy import ROLE_PERMISSION_PAGES
from backend.infrastructure.postgres_team_admin import PostgresTeamAdmin


def register(app,services):
    team=PostgresTeamAdmin(services.roster,services.security,services.tokens)

    def manager():
        actor=getattr(g,"native_actor",None)
        if not actor:return None,(jsonify(error="Sign in required."),401)
        if actor["role"] not in ("developer","super_admin"):return None,(jsonify(error="Access denied."),403)
        return actor,None

    from api.routes import team_schedule
    from backend.core.app_time import chicago_now
    from backend.infrastructure.postgres_team_schedule import TeamSchedule

    def schedule_actor(*,write=False):
        actor=getattr(g,"native_actor",None)
        if not actor: return None,(jsonify(error="Sign in required"),401)
        if actor.get("role") not in ("developer","super_admin","admin","manager"):
            return None,(jsonify(error="Manager or developer access required"),403)
        return actor,None

    team_schedule.register(app,schedule_actor,chicago_now,services.roster.get_all_user_dicts,
                           TeamSchedule(services.board_configuration))

    def change(actor,method,uid,data):
        try:return jsonify(team.change(actor,method,uid,data))
        except PermissionError as exc:return jsonify(error=str(exc)),403
        except LookupError as exc:return jsonify(error=str(exc)),404
        except ValueError as exc:return jsonify(error=str(exc)),400

    @app.route("/api/developer/users",methods=["GET","POST"])
    def api_native_team_users():
        actor,error=manager()
        if error:return error
        if request.method=="POST":
            data=request.get_json(silent=True)
            if not isinstance(data,dict):return jsonify(error="Invalid user payload."),400
            return change(actor,"POST",data.get("id"),data)
        board=services.cases.board_snapshot(actor["id"],actor["role"])
        counts=Counter(str(c.get("agent_id") or "") for c in board["cases"])
        users=sorted(services.roster.get_all_user_dicts(),key=lambda u:((u.get("name") or "").casefold(),str(u["id"])))
        return jsonify(users=[{**u,"active_cases":counts[str(u["id"])]} for u in users],
                       can_manage_developers=actor["role"]=="developer",can_edit_users=actor["role"]=="developer")

    @app.route("/api/developer/users/<int:user_id>",methods=["PATCH","DELETE"])
    def api_native_team_user(user_id):
        actor,error=manager()
        if error:return error
        data={} if request.method=="DELETE" else request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify(error="Invalid user payload."),400
        return change(actor,request.method,user_id,data)

    @app.route("/api/developer/permissions",methods=["GET","PUT"])
    def api_native_team_permissions():
        actor,error=manager()
        if error:return error
        dev=actor["role"]=="developer"
        if request.method=="GET":
            return jsonify(permissions=services.permissions.load(),pages=ROLE_PERMISSION_PAGES,can_edit_manager=dev)
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or not isinstance(body.get("permissions"),dict):
            return jsonify(error="Invalid permissions."),400
        incoming=body["permissions"]
        if not dev and set(incoming)-{"agent","super_admin","developer"}:
            return jsonify(error="Invalid permissions."),400
        try:services.permissions.save(incoming,editable_roles=("agent","super_admin") if dev else ("agent",))
        except ValueError as exc:return jsonify(error=str(exc)),400
        return jsonify(ok=True,permissions=services.permissions.load(),can_edit_manager=dev)
