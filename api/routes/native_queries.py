"""Read query parity using shared business rules and explicit native dependencies."""
from flask import g,jsonify,request
from api.routes import fleet_analytics, agent_analytics, parts_related
from backend.core.operational_analytics import matches_agent,duplicate_user_names,norm_uname
from backend.core.case_presentation import fmt_secs
from backend.core.test_case_rules import is_test_group_name
from backend.core.operational_analytics import compute_stats,build_kurtex_intelligence
from api.routes import case_queries,fleet_queries,home
from api.routes.native_workspace import category_resolver,can_move
from backend.core.case_snapshot import DataUnavailable
from backend.core.case_presentation import case_local_date,fmt_dt,serialize_case
from backend.core.app_time import chicago_now,chicago_timestamp,chicago_date_str,valid_date,today_str,week_start_str
from backend.core.test_case_rules import is_auto_test_report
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
    def serialize(case):
        return serialize_case(case,resolve_category=resolve,can_reassign=lambda c:can_move(c,g.native_actor),logger=app.logger)
    def history_test(case):
        return str(case.get("board_stage") or "").lower()=="test" or is_auto_test_report(case)
    def testing(case):
        return bool(case.get("is_test") or case.get("is_testing"))
    def load():
        return services.cases.report_candidates()
    _,_,attention,*_=home.register(app,app.logger,load,case_local_date,testing,serialize,ai,allowed,chicago_timestamp,chicago_now,
                                    cases_version=version,maintenance_report=is_maintenance_report)
    case_queries.register(app,app.logger,DataUnavailable,allowed,valid_date,load,chicago_date_str,testing,chicago_now,attention,
                          case_local_date,today_str,week_start_str,history_test,lambda:{},serialize,lambda c:c["id"],
                          maintenance_report=is_maintenance_report)
    fleet_queries.register(app,app.logger,DataUnavailable,None,allowed,chicago_now,load,case_local_date,resolve,serialize,fmt_dt,
                           cases_version=version)
    fleet_analytics.register(app,app.logger,DataUnavailable,lambda:"native",load,fmt_dt,case_local_date,history_test,chicago_now,cases_version=version)
    agent_analytics.register(app,app.logger,DataUnavailable,load,services.roster.get_all_user_dicts,allowed,serialize)

    parts_related.register(app,load,history_test,is_test_group_name,serialize,part_lookup=services.parts.catalog.get_part)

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
        # Deterministic extract, not an invented AI diagnosis.
        return jsonify(summary=str(case.get("issue_text") or case.get("description") or "")[:500],ai=False)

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
                  "api_native_my_profile":"my_profile","api_native_case_summary":"cases","api_parts_manual_similar_cases":"parts_manual","api_parts_manual_similar_cases_query":"parts_manual",
                  "api_native_stats":"overview","api_trends":"trends","api_comparison":"comparison","api_fleet_intelligence":"fleet_intel",
                  "api_agent":"agents","api_agents":"agents","api_native_intelligence":"kurtex_intelligence","api_native_intelligence_state":"kurtex_intelligence"}.get(endpoint)
        if required and required not in g.native_pages:
            return jsonify(error="Page access denied."),403
