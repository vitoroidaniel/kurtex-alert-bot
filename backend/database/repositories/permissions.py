"""Native role-permission persistence; all changes are transactional."""
from contextlib import contextmanager
import json
from backend.database.transactions import repository_cursor

SEED_FLAGS = ("shifts_perm_seeded", "bot_issues_perm_seeded", "users_perm_seeded")


class PermissionRepository:
    def __init__(self, db, data_dir):
        self.db = db
        self.data_dir = data_dir

    @contextmanager
    def transaction(self, *, write=False):
        with repository_cursor(self.db, self.data_dir(), write=write) as cursor:
            yield cursor

    @staticmethod
    def read(cursor):
        rows = cursor.execute("SELECT role, pages_json FROM role_permissions").fetchall()
        flags = {}
        for key in SEED_FLAGS:
            flags[key] = bool(cursor.execute("SELECT value FROM meta WHERE key=%s", (key,)).fetchone())
        return rows, flags

    @staticmethod
    def save(cursor, permissions):
        for role, pages in permissions.items():
            cursor.execute(
                "INSERT INTO role_permissions(role,pages_json) VALUES(%s,%s) "
                "ON CONFLICT(role) DO UPDATE SET pages_json=excluded.pages_json",
                (role, json.dumps(pages)),
            )
        for key in SEED_FLAGS:
            cursor.execute(
                "INSERT INTO meta(key,value) VALUES(%s,'1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'",
                (key,),
            )
