"""Who has a case. Telegram names change ("Mitrea Victor", "Victor"), the account doesn't."""
from collections import Counter


def norm_uname(value):
    """A Telegram username for comparison: no spaces, no leading '@', lower case."""
    return str(value or "").strip().lstrip("@").lower()


def duplicate_user_names(users):
    counts = Counter(str(u.get("name") or u.get("first_name") or "").strip().casefold() for u in users)
    return {name for name, count in counts.items() if name and count > 1}


def agent_roster(users):
    """Team members by id, by username and by name. A name that two people share points to nobody."""
    shared = duplicate_user_names(users)
    names = {u["name"].strip().casefold(): u for u in users if str(u.get("name") or "").strip()}
    return ({str(u["id"]): u for u in users},
            {norm_uname(u.get("username")): u for u in users if norm_uname(u.get("username"))},
            {name: u for name, u in names.items() if name not in shared})


def agent_person(case, roster):
    """(key, id, name) of who has the case."""
    by_id, by_username, by_name = roster
    aid, username, name = str(case.get("agent_id") or "").strip(), norm_uname(case.get("agent_username")), str(case.get("agent_name") or "").strip()
    user = by_id.get(aid) or by_username.get(username) or (by_name.get(name.casefold()) if not aid and not username else None)
    if user:
        return str(user["id"]), str(user["id"]), str(user.get("name") or name).strip()
    return aid or username or name.casefold(), aid, name


NOBODY_KNOWN = ({}, {}, {})


def saved_name(case):
    """The name as saved on the case, for callers without a team list."""
    return agent_person(case, NOBODY_KNOWN)


def matches_agent(case, user, duplicate_names=None):
    if user.get("id") and case.get("agent_id"):
        return str(case["agent_id"]) == str(user["id"])
    c_uname = norm_uname(case.get("agent_username"))
    u_uname = norm_uname(user.get("username"))
    if u_uname and c_uname:
        return c_uname == u_uname
    name = (user.get("name") or user.get("first_name") or "").strip().casefold()
    if not name or (case.get("agent_name") or "").strip().casefold() != name:
        return False
    # Prevent cross-attribution when two users share the same first name (e.g. two "Daniel"s)
    if c_uname and not u_uname:
        return False
    if case.get("agent_id") and not user.get("id"):
        return False
    if duplicate_names and name in duplicate_names:
        return False
    return True
