"""Exercise financial writes on a verified imported SQLite fixture in PostgreSQL."""
import json
import os
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from psycopg import sql
from backend.ai.fleet_expenses import case_total_cents
from backend.infrastructure.case_domain_migration import source_rows, copy_and_verify
from backend.infrastructure.case_domain_rehearsal import fixture
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.postgres_case_reader import PostgresCaseReader
from backend.infrastructure.postgres_case_expenses import CaseConflict, PostgresCaseExpenses
from backend.infrastructure.validation_probe import settings
from backend.storage.migration_inventory import checksum


def run():
    url, _, private = settings()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target, manifest = fixture(root)
        original = checksum(target / "kurtex.sqlite3")
        with patch.dict(os.environ, {"DATA_DIR": str(root / "source")}):
            from backend.storage.case_store import workspace_can_edit, workspace_revision
        suffix = uuid.uuid4().hex
        schema = "kurtex_domain_" + suffix
        core_schema = "kurtex_core_" + suffix
        meta = sql.Identifier(core_schema,"meta")
        with Postgres(url, private_only=private) as pg:
            copy_and_verify(pg, source_rows(target, manifest), schema)
            try:
                # Existing isolated fixture must provision the same shared
                # version row used by native case writers. No business rows added.
                with pg.transaction() as conn:
                    conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(core_schema)))
                    conn.execute(sql.SQL("CREATE TABLE {} (key text PRIMARY KEY,value text NOT NULL)").format(meta))
                reader = PostgresCaseReader(pg, schema)
                writer = PostgresCaseExpenses(pg, schema, can_edit=workspace_can_edit, revision=workspace_revision)
                writer.prepare_rehearsal()
                ident = "synthetic-case-1"
                initial = reader.get(ident)
                rev = workspace_revision(initial)
                before_related = reader.related(ident)
                actor = {"id":101,"name":"QA","role":"agent"}
                audit = sql.Identifier(schema, "financial_audit")
                with pg.transaction(read_only=True) as conn:
                    before_count = conn.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(audit)).fetchone()["n"]
                try:
                    writer.replace_expenses(ident, actor, [], expected_revision=rev)
                    raise AssertionError("Unconfirmed clear accepted")
                except ValueError:
                    pass
                try:
                    writer.replace_expenses(ident, {"id":12,"role":"guest"}, [], expected_revision=rev, confirm_clear=True)
                    raise AssertionError("Unauthorized edit accepted")
                except PermissionError:
                    pass
                assert reader.get(ident) == initial
                def edit(i):
                    try:
                        return writer.replace_expenses(ident, actor, [
                            {"id":"part","type":"Parts","amount":"100.25"},
                            {"id":"labor","type":"Shop repair","amount":"25.50"},
                        ], expected_revision=rev)
                    except CaseConflict:
                        return None
                with ThreadPoolExecutor(max_workers=4) as pool:
                    winners = [x for x in pool.map(edit, range(12)) if x]
                assert len(winners) == 1
                saved = reader.get(ident)
                assert case_total_cents(saved) == 12575 and saved["amount"] == "125.75"
                assert reader.related(ident) == before_related
                assert saved["workspace_notes"] == initial["workspace_notes"]
                assert saved["workspace_attachments"] == initial["workspace_attachments"]
                with pg.transaction(read_only=True) as conn:
                    assert conn.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(audit)).fetchone()["n"] == before_count + 1
                    row = conn.execute(sql.SQL("SELECT before_json,after_json FROM {} ORDER BY id DESC LIMIT 1").format(audit)).fetchone()
                    assert json.loads(row["before_json"])["amount"] == "$1,200.50"
                    assert json.loads(row["after_json"])["amount"] == "125.75"
                # A failed downstream audit insert must undo the case UPDATE.
                with pg.transaction() as conn:
                    conn.execute(sql.SQL("ALTER TABLE {} ADD CHECK (source IS DISTINCT FROM 'postgres-expense-rehearsal') NOT VALID").format(audit))
                try:
                    writer.replace_expenses(ident, actor, [], expected_revision=workspace_revision(saved), confirm_clear=True)
                    raise AssertionError("Audit failure did not roll back")
                except AssertionError:
                    raise
                except Exception:
                    pass
                assert reader.get(ident) == saved
                return {"concurrent_writers":12,"successful_writes":1,"exact_cents":12575,
                        "historical_raw_amount_preserved":True,"unauthorized_denied":True,
                        "unconfirmed_clear_denied":True,"notes_and_files_preserved":True,
                        "audit_failure_rolled_back":True,"source_unchanged":checksum(target/"kurtex.sqlite3")==original}
            finally:
                with pg.transaction() as conn:
                    conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
                    conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(core_schema)))


if __name__ == "__main__":
    print("[EXPENSE WRITE REHEARSAL] " + json.dumps(run(), sort_keys=True))
