"""Identity helpers shared by the PostgreSQL routes."""
from threading import Lock

from flask import g

from backend.core import agent_identity
from backend.core.operational_analytics import build_kurtex_intelligence
from backend.core.test_case_rules import is_testing
from backend.storage import db


def website_role(role):
    return "super_admin" if role in ("manager", "admin", "super_admin") else ("developer" if role == "developer" else "agent")


def agents(services):
    """(roster(), agent_person(case, roster=None)). The team list is read once per request."""
    def roster():
        if not hasattr(g, "agent_roster"):
            g.agent_roster = agent_identity.agent_roster(services.roster.get_all_user_dicts())
        return g.agent_roster

    def person(case, known=None):
        return agent_identity.agent_person(case, known or roster())
    return roster, person


def case_tags(app,services):
    """Fleet findings by case, computed once per change of the cases, not once per agent or case."""
    if "case_tags" in app.extensions:
        return app.extensions["case_tags"]
    lock,cached=Lock(),{}

    def tags():
        version=db.get_version("cases_version")
        with lock:
            if cached.get("version")!=version:
                _,found=build_kurtex_intelligence(services.cases.report_candidates(),is_testing)
                cached.update(version=version,tags=found)
            return cached["tags"]
    app.extensions["case_tags"]=tags
    return tags
