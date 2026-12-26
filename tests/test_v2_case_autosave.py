"""End-to-end autosave rehearsal with disposable schemas on a local PostgreSQL server."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from urllib.parse import urlsplit
from uuid import uuid4

from flask import Flask
from api.routes import case_detail, workspace_mutations
from backend.core.case_autosave import autosave_base_matches, workspace_edit_base


class FieldComparison(unittest.TestCase):
    def test_missing_and_changed_baselines(self):
        case = {"unit_number": "37", "amount": 0}
        self.assertEqual(workspace_edit_base(case)["amount"], "0")
        for base in (None, {}, {"unit_number": "38"}):
            self.assertFalse(autosave_base_matches(case, {"unit_number": "39"}, base))

    def test_legacy_expense_identity(self):
        row = {"type": "Parts", "amount": "12.50", "shop": "Synthetic"}
        case = {"expenses": [row]}
        base = {"expenses": [dict(row, id="old")]}
        self.assertTrue(autosave_base_matches(case, {"expenses": []}, base))
        base["expenses"][0]["amount"] = "13.00"
        self.assertFalse(autosave_base_matches(case, {"expenses": []}, base))


@unittest.skipUnless(os.getenv("KURTEX_LOCAL_TEST_PG"), "Requires local test PostgreSQL")
class AutosaveHTTP(unittest.TestCase):
    def test_concurrent_writes(self):
        from psycopg import sql
        from backend.infrastructure import case_domain_migration, core_domain_migration
        from backend.infrastructure.case_runtime_schema import prepare
        from backend.infrastructure.postgres import Postgres
        from backend.infrastructure.postgres_workspace import (
            PostgresWorkspace, PostgresWorkspaceTransaction, workspace_revision, workspace_can_edit,
        )
        url = os.environ["KURTEX_LOCAL_TEST_PG"]
        self.assertIn(urlsplit(url).hostname, ("127.0.0.1", "::1"))
        suffix = uuid4().hex
        domain, core = "kurtex_domain_" + suffix, "kurtex_core_" + suffix
        actor = {"id": "13", "name": "Synthetic", "role": "agent"}
        original = dict(id="test", status="reported", unit_number="37", issue_text="Original",
                        load_type="Empty", pickup="Depot", setpoint="12", amount="120.50")
        with Postgres(url) as pg, tempfile.TemporaryDirectory() as folder:
            sqlite3.connect(Path(folder) / "kurtex.sqlite3").close()
            created = []
            try:
                for module, name in [(case_domain_migration, domain), (core_domain_migration, core)]:
                    module.copy_and_verify(pg, {key: [] for key in module.TABLES}, name)
                    created.append(name)
                prepare(pg, domain, folder)
                from backend.infrastructure.postgres_board_configuration import PostgresBoardConfiguration
                from backend.infrastructure.postgres_store_connection import PostgresStoreDatabase
                from backend.storage import db, team_schedule_store as schedule
                from backend.infrastructure.postgres_active_alerts import PostgresActiveAlerts
                from backend.infrastructure.postgres_case_lifecycle import PostgresCaseLifecycle
                config = PostgresBoardConfiguration(pg, domain, core)
                with db.using_database(PostgresStoreDatabase(pg, suffix)):
                    block = schedule.create_block(dict(user_name="Test", start_date="2026-12-15"))
                    self.assertEqual(schedule.list_blocks("2026-12-15", "2026-12-16"), [block])
                    self.assertEqual(schedule.update_block(block["id"], {"title": "Duty"})["title"], "Duty")
                    self.assertTrue(schedule.delete_block(block["id"]))
                    schedule.create_blocks_bulk([dict(user_name="Test",start_date="2026-12-15")])
                    self.assertEqual(schedule.year_day_counts(2026)["2026-12-15"],1)
                    schedule.upsert_member_rate("13",dict(rate=12.5,user_name="Test"))
                    self.assertEqual(schedule.list_member_rates()["13"]["rate"],12.5)
                    schedule.update_payroll_settings({"break_minutes":15})
                    self.assertEqual(schedule.get_payroll_settings()["break_minutes"],15)
                    adjustment=schedule.create_payroll_adjustment(dict(user_id="13",user_name="Test",kind="bonus",
                        effective_date="2026-12-15",amount=27.5))
                    self.assertTrue(schedule.delete_payroll_adjustment(adjustment["id"]))
                    self.assertTrue(schedule.list_audit_log())
                with self.assertRaises(PermissionError):
                    config.change_expense_types("POST", {"name": "Fuel"}, actor)
                config.change_expense_types("POST", {"name": "Fuel"}, dict(actor, role="super_admin"))
                self.assertIn("Fuel", config.expense_types())
                cases = PostgresCaseLifecycle(pg, domain, core, is_maintenance_report=lambda *_: False)
                queue = PostgresActiveAlerts(pg, suffix)
                def deliver(record):
                    return cases.create_case("telegram", "Driver", "", "Group", "Help", alert_record=record)
                with self.assertRaises(ValueError):
                    deliver("invalid")
                self.assertIsNone(cases.get_case("telegram"))
                with ThreadPoolExecutor(2) as pool:
                    self.assertEqual(sum(map(bool, pool.map(deliver, [{}, {}]))), 1)
                self.assertIn("telegram", queue.load_active_alerts())
                self.assertTrue(queue.save_unassigned_alert_delivery("telegram", {}))
                cases.assign_case("telegram", 13, "Synthetic", "")
                self.assertFalse(queue.save_unassigned_alert_delivery("telegram", {}))
                workspace = PostgresWorkspace(pg, domain, core)
                with pg.transaction() as conn:
                    PostgresWorkspaceTransaction(conn, domain, core).save(
                        original, create=True, event_type="created", actor_id="13", actor_name="Synthetic")

                def lookup(key):
                    with pg.transaction() as conn:
                        return PostgresWorkspaceTransaction(conn, domain, core).get_case(key), False

                app = Flask(__name__)
                app.testing = True
                case_detail.register_with_lookup(
                    app, app.logger, RuntimeError, lookup_case=lookup, viewer=lambda: actor,
                    serialize_case=lambda case: {"id": case["id"]}, viewer_role=lambda user: user["role"],
                    intelligence_tags=lambda case: [], format_date=str, format_duration=str,
                    issue_categories=list, can_move=lambda *args: True, telegram_media=lambda case: [],
                    normalize_notes=list, can_manage=lambda *args: False, delete_permissions=lambda *args: (False, False),
                    can_edit=workspace_can_edit, revision=workspace_revision, expense_types=config.expense_types)
                workspace_mutations.register(
                    app, app.logger, actor_lookup=lambda: (actor, None), issue_categories=list,
                    allowed_stage=lambda stage: True, users=list, resolve_active_agent=None,
                    serialize_case=dict, normalize_notes=list, workspace_revision=workspace_revision,
                    write_case=workspace.write, undo_case=None, expense_options=lambda _: config.expense_types())
                detail = app.test_client().get("/api/case?id=test").get_json()
                base = detail["edit_base_fields"]

                def patch(fields, baseline=base, revision=detail["revision"]):
                    return app.test_client().patch("/api/workspace/cases/test", json={
                        "action": "edit", "strict_base_fields": True, "fields": fields,
                        "revision": revision, "base_fields": baseline})

                with ThreadPoolExecutor(max_workers=2) as pool:
                    replies = list(pool.map(patch, [{"issue_text": "One"}, {"issue_text": "Two"}]))
                self.assertEqual(sorted(r.status_code for r in replies), [200, 409])
                winner = next(r.get_json() for r in replies if r.status_code == 200)
                self.assertEqual(patch({"unit_number": "42"}, {}, winner["revision"]).status_code, 409)
                self.assertEqual(patch({"vehicle_type": "truck"}).status_code, 409)
                self.assertEqual(patch({"amount": ""}).status_code, 409)
                merged = patch({"unit_number": "42"})
                self.assertEqual(merged.status_code, 200)
                stored = lookup("test")[0]
                self.assertEqual(merged.get_json()["edit_base_fields"], workspace_edit_base(stored))
                self.assertEqual(stored["issue_text"], winner["edit_base_fields"]["issue_text"])
                self.assertEqual(stored["unit_number"], "42")
                for field in ("pickup", "setpoint", "amount"):
                    self.assertEqual(stored[field], original[field])
                latest=app.test_client().get("/api/case?id=test").get_json()
                self.assertIn("Fuel", latest["expense_types"])
                def save_type(label):
                    return patch({"expenses":[{"type":label,"shop":"Test","amount":"120.50"}]},
                                 latest["edit_base_fields"], latest["revision"])
                self.assertEqual(save_type("Unknown choice").status_code,409)
                self.assertEqual(save_type("Fuel").status_code,200)
                self.assertEqual(lookup("test")[0]["expenses"][0]["type"],"Fuel")
            finally:
                for name in created:
                    with pg.transaction() as conn:
                        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))
