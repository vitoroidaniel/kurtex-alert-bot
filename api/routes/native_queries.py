"""Read query parity using shared business rules and explicit native dependencies."""
from flask import g,jsonify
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
    @app.before_request
    def query_permissions():
        from flask import request
        endpoint=request.endpoint
        required={"api_home_briefing":"cases","api_home_agent_dashboard":"cases","api_home_ai_summary":"cases",
                  "api_unit":"cases","api_issue_search":"cases","api_fleet":"fleet","api_cases":"cases"}.get(endpoint)
        if required and required not in g.native_pages:
            return jsonify(error="Page access denied."),403
