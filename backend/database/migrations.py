"""Ordered, checksum-verified core schema upgrades after the verified baseline.

Applied only by the fenced staging bootstrap. Each upgrade and its receipt
commit together. Existing installations retain migration_receipt version 1.
"""
from dataclasses import dataclass
from hashlib import sha256

from backend.database.transactions import core_transaction


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]

    @property
    def checksum(self):
        return sha256("\n".join(self.statements).encode("utf-8")).hexdigest()


MIGRATIONS = (
    Migration(2, "notification_cursor_and_author_lookup", (
        "CREATE INDEX IF NOT EXISTS idx_notifications_inbox_cursor ON kurtex_core.notifications(user_key, created_at DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_case_notes_author ON kurtex_core.case_notes(author_id)",
    )),
    Migration(3, "history_status_and_sort_indexes", (
        "CREATE INDEX IF NOT EXISTS idx_cases_status_history_cursor ON kurtex_core.cases(status, opened_at DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_cases_unit_history_sort ON kurtex_core.cases(lower(unit_number), id)",
        "CREATE INDEX IF NOT EXISTS idx_cases_driver_history_sort ON kurtex_core.cases(lower(driver_name), id)",
        "CREATE INDEX IF NOT EXISTS idx_cases_status_history_sort ON kurtex_core.cases(status, id)",
    )),
)


def _expected(migrations):
    versions = [m.version for m in migrations]
    if versions != list(range(2, 2 + len(versions))):
        raise RuntimeError("Core migration versions must be contiguous from version 2")
    return {m.version: (m.name, m.checksum) for m in migrations}


def _installed(conn):
    return {version: (name, checksum) for version, name, checksum in conn.execute(
        "SELECT version,name,checksum FROM kurtex_core.schema_migrations ORDER BY version")}


def apply_migrations(migrations=MIGRATIONS):
    expected = _expected(migrations)
    # The exclusive writer barrier prevents any old or new core writer from
    # racing schema changes. No data deletion, source re-import or fallback.
    with core_transaction(write=True) as conn:
        conn.execute("SET LOCAL statement_timeout = '120s'")
        conn.execute("""CREATE TABLE IF NOT EXISTS kurtex_core.schema_migrations(
            version integer PRIMARY KEY, name text NOT NULL, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now())""")
        installed = _installed(conn)
        if sorted(installed) != list(range(2, 2 + len(installed))):
            raise RuntimeError("Core migration ledger contains gaps")
        for version, receipt in installed.items():
            if expected.get(version) != receipt:
                raise RuntimeError("Unknown or modified core migration: " + str(version))
        applied = []
        for migration in migrations:
            if migration.version in installed:
                continue
            for statement in migration.statements:
                conn.execute(statement)
            conn.execute("INSERT INTO kurtex_core.schema_migrations(version,name,checksum) VALUES(%s,%s,%s)",
                         (migration.version, migration.name, migration.checksum))
            applied.append(migration.version)
        return applied


def migrations_ready(conn, migrations=MIGRATIONS):
    if not conn.execute("SELECT to_regclass('kurtex_core.schema_migrations')").fetchone()[0]:
        return not migrations
    return _installed(conn) == _expected(migrations)
