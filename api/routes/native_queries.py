"""Read query parity using shared business rules and explicit native dependencies."""
from flask import g,jsonify,request
from api.routes import fleet_analytics, agent_analytics, parts_related, operational_intelligence, workspace_insights
from backend.ai.issue_summaries import summarize
from backend.core.operational_analytics import matches_agent,duplicate_user_names,norm_uname
from backend.core.case_presentation import fmt_secs
from backend.core.test_case_rules import is_test_group_name
from backend.core.operational_analytics import compute_stats,build_kurtex_intelligence
from api.routes import case_queries,fleet_queries,home,home_overview
from api.routes.native_common import agents,case_tags
from api.routes.native_workspace import category_resolver,can_move
from backend.core.case_snapshot import DataUnavailable
from backend.core.case_presentation import case_local_date,fmt_dt,serialize_case
from backend.core.app_time import chicago_now,chicago_timestamp,chicago_date_str,valid_date,today_str,week_start_str
from backend.core.test_case_rules import is_auto_test_report
from backend.infrastructure.postgres_board_configuration import BUILTIN_NAMES
from backend.infrastructure.postgres_workspace import is_maintenance_report


def register(app,services,ai):
    def allowed():
        return g.native_pages
    def version():
        actor=g.native_actor
        return services.cases.board_watermark(actor["id"],actor["role"])["version"]
    def resolve(case):
        if not hasattr(g,"native_category_resolver"):
            g.native_category_resolver=category_resolver(services)
        return g.native_category_resolver(case)
    roster,agent_person=agents(services)
    def serialize(case):
        return serialize_case(case,resolve_category=resolve,can_reassign=lambda c:can_move(c,g.native_actor),logger=app.logger,agent_person=agent_person)
    def categories():
        return services.board_configuration.snapshot()["issue_categories"]
    def history_test(case):
        return str(case.get("board_stage") or "").lower()=="test" or is_auto_test_report(case)
    def testing(case):
        return bool(case.get("is_test") or case.get("is_testing"))
    def load():
        if not hasattr(g,'native_case_snapshot'):g.native_case_snapshot=services.cases.report_candidates()
        return g.native_case_snapshot
    timestamp,_,attention,*_=home.register(app,app.logger,load,case_local_date,testing,serialize,ai,allowed,chicago_timestamp,chicago_now,
                                    cases_version=version,maintenance_report=is_maintenance_report)
    case_queries.register(app,app.logger,DataUnavailable,allowed,valid_date,load,chicago_date_str,testing,chicago_now,attention,
                          case_local_date,today_str,week_start_str,history_test,case_tags(app,services),serialize,lambda c:c["id"],agent_person,
                          maintenance_report=is_maintenance_report,history_page=services.cases.history_page,issue_categories=categories,resolve_category=resolve)
    fleet_queries.register(app,app.logger,DataUnavailable,None,allowed,chicago_now,load,case_local_date,resolve,serialize,fmt_dt,ai,
                           cases_version=version)
    fleet_analytics.register(app,app.logger,DataUnavailable,lambda:"native",load,fmt_dt,case_local_date,history_test,chicago_now,cases_version=version)
    agent_analytics.register(app,app.logger,DataUnavailable,load,services.roster.get_all_user_dicts,allowed,serialize)

    def lanes():
        board=services.board_configuration.snapshot()
        return board["lane_labels"],set(board["deleted_builtin_lanes"]),board["custom_lanes"],BUILTIN_NAMES
    def shift():
        state=services.roster.get_on_shift_state()
        return {"name":", ".join(s["name"] for s in state["active_shifts"]),
                "people":[{"id":str(u["id"]),"name":str(u.get("name") or u.get("username") or "")} for u in state["on_duty_users"]]}
    def versions():
        from backend.storage import db
        return [db.get_version(key) for key in ("cases_version","users_version")]
    home_overview.register(app,app.logger,scope=lambda:services.import_id,allowed_pages=allowed,versions=versions,load_cases=load,
        is_testing=testing,maintenance_report=is_maintenance_report,lanes=lanes,roster=roster,agent_person=agent_person,now=chicago_now,
        date_of=chicago_date_str,timestamp=timestamp,case_date=case_local_date,shift=shift)

    parts_related.register(app,load,history_test,is_test_group_name,serialize,part_lookup=services.parts.catalog.get_part)

    operational_intelligence.register(app,app.logger,lambda:[c for c in load() if not history_test(c) and not testing(c)],fmt_dt,serialize,fail_closed=True)
    def insight_actor():
        if "cases" not in g.native_pages:return None,(jsonify(error="Page access denied."),403)
        return g.native_actor,None
    def insight_lookup(cid):
        case,ambiguous=services.cases.get_case_or_prefix(cid)
        from backend.core.case_snapshot import normalize
        return (normalize(case) if case else None),ambiguous
    workspace_insights.register(app,app.logger,insight_actor,lambda:[c for c in load() if not testing(c) and not history_test(c)],
        insight_lookup,is_maintenance_report,testing,history_test,fmt_dt,ai,
        can_read_target=lambda c,actor:actor["role"]=="developer" or not (testing(c) or history_test(c)))

    @app.get("/api/agents/<int:agent_id>/cases")
    def api_native_agent_cases(agent_id):
        actor=g.native_actor
        if actor["role"] not in ("developer","super_admin") and actor["id"]!=agent_id:return jsonify(error="forbidden"),403
        try:limit=max(1,min(int(request.args.get("limit",100)),500))
        except (ValueError,TypeError):limit=100
        status=request.args.get("status","active").strip().lower()
        try:cases=services.cases.agent_cases(agent_id,status,limit)
        except ValueError as exc:return jsonify(error=str(exc)),400
        rows=[serialize(c) for c in cases if actor["role"]=="developer" or not (testing(c) or history_test(c))]
        return jsonify(agent_id=agent_id,status=status,total=len(rows),cases=rows)

    @app.get("/api/developer/users/<int:user_id>/cases")
    def api_native_team_cases(user_id):
        actor=g.native_actor
        if actor["role"] not in ("developer","super_admin"):return jsonify(error="forbidden"),403
        from backend.infrastructure.postgres_case_reader import PostgresCaseReader
        active=[];done=[]
        for c in services.cases.team_case_candidates(user_id):
            if str(c.get("agent_id") or "")!=str(user_id) or not is_maintenance_report(c) or c.get("board_hidden"):continue
            if actor["role"]!="developer" and (testing(c) or history_test(c)):continue
            if PostgresCaseReader.active_board_case(c):active.append(c)
            elif c.get("status")=="done" and any(isinstance(h,dict) and h.get("action")=="close" for h in c.get("workspace_history") or []):done.append(c)
        active.sort(key=lambda c:c.get("reported_at") or c.get("opened_at") or "",reverse=True)
        done.sort(key=lambda c:c.get("closed_at") or "",reverse=True)
        return jsonify(ok=True,user=services.roster.get_user(user_id) or {"id":user_id,"name":f"Agent {user_id}"},active_cases=[serialize(c) for c in active],
            done_cases=[serialize(c) for c in done[:40]],roster=sorted(services.roster.get_all_user_dicts(),key=lambda u:((u.get("name") or "").casefold(),str(u["id"]))))

    @app.get("/api/my_profile")
    def api_native_my_profile():
        actor=g.native_actor
        user={**actor,"first_name":actor.get("name","")}
        names=duplicate_user_names(services.roster.get_all_user_dicts())
        cases=[c for c in load() if matches_agent(c,user,duplicate_names=names) and (actor["role"]=="developer" or not history_test(c))]
        total=len(cases);done=sum(c.get("status")=="done" for c in cases)
        recent=sorted(cases,key=lambda c:c.get("opened_at") or "",reverse=True)[:10]
        today=[c for c in cases if case_local_date(c)==today_str()]
        week=[c for c in cases if (case_local_date(c) or "")>=week_start_str()]
        rt=[c["response_secs"] for c in cases if isinstance(c.get("response_secs"),(int,float))]
        return jsonify(id=actor["id"],name=user["first_name"],username=norm_uname(actor.get("username")),role=actor["role"],total=total,done=done,
            missed=sum(c.get("status")=="missed" for c in cases),avg_resp=fmt_secs(int(sum(rt)/len(rt)) if rt else 0),rate=round(done/total*100) if total else 0,
            today_total=len(today),today_done=sum(c.get("status")=="done" for c in today),week_total=len(week),week_done=sum(c.get("status")=="done" for c in week),recent=[serialize(c) for c in recent])

    @app.get("/api/case-summary")
    def api_native_case_summary():
        cid=request.args.get("id","").strip()
        if not 1<=len(cid)<=160:return jsonify(error="Invalid case ID"),400
        case,ambiguous=services.cases.get_case_or_prefix(cid)
        if ambiguous:return jsonify(error="Ambiguous case ID. Use the full ID."),409
        if not case or (history_test(case) and g.native_actor["role"]!="developer"):return jsonify(error="Case not found"),404
        summary,by_ai=summarize(case.get("issue_text") or case.get("description") or "",state=services.issue_summaries(),ai_call=ai,logger=app.logger)
        return jsonify(summary=summary,ai=by_ai)

    @app.get("/api/stats")
    def api_native_stats():
        return jsonify(compute_stats(load(),services.roster.get_all_user_dicts(),history_test))

    @app.route("/api/kurtex_intelligence",methods=["GET"])
    def api_native_intelligence():
        findings,_=build_kurtex_intelligence(load(),history_test)
        state=services.document("intelligence-state",dict).read()
        for finding in findings:finding["state"]=state.get(finding["id"],{}).get("state","new")
        return jsonify(findings=findings,generated_at=chicago_now().isoformat(),source="live case history")

    @app.post("/api/kurtex_intelligence/state")
    def api_native_intelligence_state():
        data=request.get_json(silent=True)
        if not isinstance(data,dict):return jsonify(error="Invalid intelligence state."),400
        fid=data.get("id");value=data.get("state")
        if not isinstance(fid,str) or not 1<=len(fid)<=250 or value not in ("new","watching","acknowledged","investigating","resolved","dismissed"):
            return jsonify(error="Invalid intelligence state."),400
        findings,_=build_kurtex_intelligence(load(),history_test)
        if fid not in {f["id"] for f in findings}:return jsonify(error="Finding not found."),404
        with services.document("intelligence-state",dict).edit() as state:
            state[fid]={"state":value,"updated_at":chicago_now().isoformat(),"updated_by":g.native_actor.get("name","")}
        return jsonify(ok=True,state=value)

    @app.before_request
    def query_permissions():
        from flask import request
        endpoint=request.endpoint
        required={"api_home_briefing":"cases","api_home_agent_dashboard":"cases","api_home_ai_summary":"cases",
                  "api_unit":"cases","api_issue_search":"cases","api_fleet":"fleet","api_cases":"cases",
                  "api_native_agent_cases":"cases","api_native_team_cases":"users","api_recurring_problems":"fleet_intel","api_similar_cases":"cases","api_part_cases":"parts_manual",
                  "api_native_my_profile":"my_profile","api_native_case_summary":"cases","api_parts_manual_similar_cases":"parts_manual","api_parts_manual_similar_cases_query":"parts_manual",
                  "api_native_stats":"overview","api_trends":"trends","api_comparison":"comparison","api_fleet_intelligence":"fleet_intel",
                  "api_agent":"agents","api_agents":"agents","api_native_intelligence":"kurtex_intelligence","api_native_intelligence_state":"kurtex_intelligence"}.get(endpoint)
        if required and required not in g.native_pages:
            return jsonify(error="Page access denied."),403
