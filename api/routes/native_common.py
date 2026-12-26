"""Identity helpers shared by the PostgreSQL routes."""
from flask import g

from backend.core import agent_identity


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
