"""Permission policy independent of Flask and HTTP sessions."""
import json

ROLE_PERMISSION_DEFAULTS = {
    "agent": ["overview","cases","missed","kurtex_intelligence","fleet","fleet_intel","parts_manual","ai_assistant","report_issue","my_profile"],
    "super_admin": ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","agents","shifts","users","bot_issues","report_issue","my_profile"],
    "developer": ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","ai_knowledge","agents","shifts","bot_issues","report_issue","users","developer","my_profile"],
}
ROLE_PERMISSION_PAGES = ["overview","cases","missed","leaderboard","kurtex_intelligence","trends","comparison","fleet","fleet_intel","parts_manual","ai_assistant","ai_knowledge","agents","shifts","users","bot_issues","report_issue"]


class PermissionUnavailable(RuntimeError):
    pass


def website_role(role):
    return "super_admin" if role in ("manager", "admin", "super_admin") else ("developer" if role == "developer" else "agent")


def effective_role(session_user, get_user, *, strict):
    user = session_user or {}
    uid = user.get("id")
    stored = get_user(uid) if uid is not None else None
    if strict:
        if not stored or stored.get("role") not in ("agent", "developer", "manager", "admin", "super_admin"):
            return "unauthorized"
        return website_role(stored["role"])
    return website_role((stored or user).get("role"))


class PermissionService:
    def __init__(self, repository, logger, strict):
        self.repository = repository
        self.logger = logger
        self.strict = strict

    @staticmethod
    def _resolve(rows, flags):
        data = {role: list(pages) for role, pages in ROLE_PERMISSION_DEFAULTS.items()}
        for row in rows:
            role = row["role"]
            if role in ("agent", "super_admin"):
                vals = json.loads(row["pages_json"])
                if isinstance(vals, list):
                    data[role] = [x for x in vals if x in ROLE_PERMISSION_PAGES or x == "my_profile"]
        if rows:
            for flag, page in (("shifts_perm_seeded", "shifts"), ("bot_issues_perm_seeded", "bot_issues"),
                               ("users_perm_seeded", "users")):
                if not flags[flag] and page not in data["super_admin"]:
                    data["super_admin"].append(page)
        return data

    @staticmethod
    def _required_pages(data):
        for pages in data.values():
            if "overview" not in pages:
                pages.insert(0, "overview")
            for page in ("my_profile", "report_issue"):
                if page not in pages:
                    pages.append(page)
        return data

    def load(self):
        try:
            with self.repository.transaction() as cursor:
                rows, flags = self.repository.read(cursor)
                data = self._resolve(rows, flags)
            if rows and not all(flags.values()):
                # Re-read under the exclusive writer barrier before seeding.
                # A concurrent administrator edit must never be overwritten.
                with self.repository.transaction(write=True) as cursor:
                    rows, flags = self.repository.read(cursor)
                    data = self._resolve(rows, flags)
                    if rows and not all(flags.values()):
                        self.repository.save(cursor, {"super_admin": data["super_admin"]})
        except Exception as exc:
            self.logger.warning("Role permissions read failed", exc_info=True)
            if self.strict():
                raise PermissionUnavailable("Permissions are temporarily unavailable.") from exc
            data = {role: list(pages) for role, pages in ROLE_PERMISSION_DEFAULTS.items()}
        return self._required_pages(data)

    def save(self, data, *, editable_roles=("agent", "super_admin")):
        with self.repository.transaction(write=True) as cursor:
            rows, flags = self.repository.read(cursor)
            existing = self._required_pages(self._resolve(rows, flags))
            clean = {}
            for role in ("agent", "super_admin"):
                vals = data.get(role, existing[role]) if role in editable_roles else existing[role]
                if not isinstance(vals, list):
                    raise ValueError("Invalid permissions.")
                clean[role] = [x for x in ROLE_PERMISSION_PAGES if x in vals]
                if "overview" not in clean[role]:
                    clean[role].insert(0, "overview")
            self.repository.save(cursor, clean)
        return clean
