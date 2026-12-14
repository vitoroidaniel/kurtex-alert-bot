"""Tests for manager-configurable shop / repair expense options and trigger migration."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.ai import fleet_expenses
from backend.storage import backup_ops, board_order, db


class ExpenseTypesStorageAndTriggerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_read_and_save_expense_types_protects_shop_repair_default(self):
        defaults = board_order.read_expense_types(self.dir)
        self.assertEqual(defaults[0], "Shop repair")
        self.assertIn("Towing", defaults)

        saved = board_order.save_expense_types(
            ["  Washout ", "towing", "Towing", "", "Reefer   fuel"],
            data_dir=self.dir,
        )
        self.assertEqual(saved[0], "Shop repair")
        self.assertEqual(saved[1:], ["Washout", "towing", "Reefer fuel"])
        self.assertEqual(board_order.read_expense_types(self.dir), saved)

    def test_normalize_expenses_allows_configured_and_preserves_historical_types(self):
        configured = ["Shop repair", "Washout", "Towing"]
        strict_ok = fleet_expenses.normalize_expenses(
            [{"type": "washout", "shop": "Blue Beacon", "amount": "85.00"}],
            strict=True,
            allowed_types=configured,
        )
        self.assertEqual(len(strict_ok), 1)
        self.assertEqual(strict_ok[0]["type"], "Washout")
        self.assertEqual(strict_ok[0]["amount"], "85.00")

        with self.assertRaises(ValueError):
            fleet_expenses.normalize_expenses(
                [{"type": "Unlisted Custom", "shop": "Acme", "amount": "20.00"}],
                strict=True,
                allowed_types=configured,
            )

        # Even if Washout is later removed from workspace options, historical reads & Fleet Expenses preserve it.
        case = {
            "id": "case-hist-1",
            "status": "reported",
            "unit_number": "R324",
            "vehicle_type": "reefer",
            "issue_text": "Trailer washout",
            "shop_info": "Blue Beacon",
            "amount": "85.00",
            "expenses": strict_ok,
        }
        resolved = fleet_expenses.resolve_case_expense(case)
        self.assertEqual(resolved["total_cents"], 8500)
        self.assertEqual(resolved["items"][0]["type"], "Washout")

        summary = fleet_expenses.summarize(
            [case],
            local_date=lambda _c: "2026-12-10",
            start="2026-12-01",
            end="2026-12-14",
        )
        by_type = {x["label"]: x for x in summary["expense_types"]}
        self.assertIn("Washout", by_type)
        self.assertEqual(by_type["Washout"]["cents"], 8500)
        self.assertEqual(summary["total_cents"], 8500)

    def test_install_expense_constraints_upgrades_legacy_trigger_without_touching_rows(self):
        db_path = self.dir / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE cases (id TEXT PRIMARY KEY, data_json TEXT NOT NULL)")
        existing_row = json.dumps({
            "id": "c-existing",
            "amount": "367.86",
            "expenses": [{"id": "e1", "type": "Shop repair", "shop": "Quality Service", "amount": "367.86"}],
        })
        conn.execute("INSERT INTO cases(id, data_json) VALUES (?, ?)", ("c-existing", existing_row))
        # Simulate an older production SQLite DB with the hardcoded 7-type trigger installed.
        legacy_invalid = """CASE WHEN json_type(NEW.data_json,'$.expenses') NOT IN ('array','null') THEN 1
            WHEN EXISTS (SELECT 1 FROM json_each(NEW.data_json,'$.expenses') AS item
              WHERE coalesce(json_extract(item.value,'$.type'),'') NOT IN
                ('Road service','Towing','Shop repair','Parts','Tires','Diagnostics','Other')) THEN 1 ELSE 0 END"""
        conn.execute(
            "CREATE TRIGGER expense_shape_insert BEFORE INSERT ON cases "
            "WHEN json_type(NEW.data_json,'$.expenses') IS NOT NULL AND (" + legacy_invalid + ")=1 "
            "BEGIN SELECT RAISE(ABORT,'Invalid structured repair expense'); END"
        )
        conn.execute(
            "CREATE TRIGGER expense_shape_update BEFORE UPDATE OF data_json ON cases "
            "WHEN json_type(NEW.data_json,'$.expenses') IS NOT NULL AND (" + legacy_invalid + ")=1 "
            "BEGIN SELECT RAISE(ABORT,'Invalid structured repair expense'); END"
        )
        conn.commit()

        # Upgrade triggers via install_expense_constraints without altering existing data.
        backup_ops.install_expense_constraints(conn)
        conn.commit()

        row_after = conn.execute("SELECT data_json FROM cases WHERE id='c-existing'").fetchone()[0]
        self.assertEqual(row_after, existing_row)

        # Custom configured expense type now inserts and updates cleanly.
        custom_doc = json.dumps({
            "id": "c-custom",
            "amount": "95.50",
            "expenses": [{"id": "e2", "type": "Washout", "shop": "Blue Beacon", "amount": "95.50"}],
        })
        conn.execute("INSERT INTO cases(id, data_json) VALUES (?, ?)", ("c-custom", custom_doc))
        conn.execute("UPDATE cases SET data_json=? WHERE id='c-custom'", (custom_doc,))

        # Invalid empty type, >64 char type, or bad amount must still abort.
        for bad_item in (
            {"id": "b1", "type": "", "shop": "X", "amount": "10.00"},
            {"id": "b2", "type": "A" * 65, "shop": "X", "amount": "10.00"},
            {"id": "b3", "type": "Washout", "shop": "X", "amount": "-5.00"},
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO cases(id, data_json) VALUES (?, ?)",
                    ("bad-" + bad_item["id"], json.dumps({"expenses": [bad_item]})),
                )

    def test_backup_select_fields_supports_custom_expense_types(self):
        case = {
            "id": "c-backup-custom",
            "amount": "95.50",
            "shop_info": "Blue Beacon",
            "expenses": [{"id": "exp_1", "type": "Washout", "shop": "Blue Beacon", "amount": "95.50"}],
        }
        selected = backup_ops.select_fields(case, "expenses")
        self.assertEqual(selected["amount"], "95.50")
        self.assertEqual(selected["expenses"][0]["type"], "Washout")

        # Still rejects malformed amounts even with custom types.
        bad_case = {
            "id": "c-backup-bad",
            "amount": "95.50",
            "shop_info": "Blue Beacon",
            "expenses": [{"id": "exp_1", "type": "Washout", "shop": "Blue Beacon", "amount": "not-a-number"}],
        }
        with self.assertRaises(ValueError):
            backup_ops.select_fields(bad_case, "expenses")

    def test_db_ensure_ready_upgrades_legacy_expense_trigger(self):
        # Create a valid DB, then replace its triggers with legacy 7-type triggers and reopen via _ensure_ready.
        with db.write_tx(self.dir) as conn:
            conn.execute("DROP TRIGGER IF EXISTS expense_shape_insert")
            conn.execute("DROP TRIGGER IF EXISTS expense_shape_update")
            legacy_invalid = """CASE WHEN json_type(NEW.data_json,'$.expenses') NOT IN ('array','null') THEN 1
                WHEN EXISTS (SELECT 1 FROM json_each(NEW.data_json,'$.expenses') AS item
                  WHERE coalesce(json_extract(item.value,'$.type'),'') NOT IN
                    ('Road service','Towing','Shop repair','Parts','Tires','Diagnostics','Other')) THEN 1 ELSE 0 END"""
            conn.execute(
                "CREATE TRIGGER expense_shape_insert BEFORE INSERT ON cases "
                "WHEN json_type(NEW.data_json,'$.expenses') IS NOT NULL AND (" + legacy_invalid + ")=1 "
                "BEGIN SELECT RAISE(ABORT,'Invalid structured repair expense'); END"
            )
            conn.execute(
                "CREATE TRIGGER expense_shape_update BEFORE UPDATE OF data_json ON cases "
                "WHEN json_type(NEW.data_json,'$.expenses') IS NOT NULL AND (" + legacy_invalid + ")=1 "
                "BEGIN SELECT RAISE(ABORT,'Invalid structured repair expense'); END"
            )
        db._INITIALIZED_DBS.discard(str((self.dir / "kurtex.sqlite3").resolve()))
        with db.write_tx(self.dir) as conn:
            custom_doc = json.dumps({
                "id": "c-via-db-init",
                "amount": "45.00",
                "expenses": [{"id": "e1", "type": "Washout", "shop": "Blue Beacon", "amount": "45.00"}],
            })
            conn.execute(
                "INSERT INTO cases(id, status, data_json) VALUES (?, 'reported', ?)",
                ("c-via-db-init", custom_doc),
            )


class ExpenseTypesApiTests(unittest.TestCase):
    def setUp(self):
        import os
        from unittest.mock import patch
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.dir),
                "KURTEX_BACKUP_DATA_DIR": str(self.dir),
                "API_SESSION_SECRET": "isolated-expense-types-test-key",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        from api import server
        from backend.storage import case_store, user_store, web_security
        self.server = server
        self.web_security = web_security
        self.case_store = case_store
        p_server_dir = patch.object(server, "DATA_DIR", self.dir)
        p_case_dir = patch.object(case_store, "_storage_dir", return_value=self.dir)
        p_user_dir = patch.object(user_store, "DATA_DIR", self.dir)
        for p in (p_server_dir, p_case_dir, p_user_dir):
            p.start()
            self.addCleanup(p.stop)
        user_store.add_user(201, "Test Agent", "agent_u", "agent")
        user_store.add_user(202, "Test Manager", "mgr_u", "super_admin")
        self.case = {
            "id": "exp-api-case-1",
            "status": "reported",
            "source": "workspace",
            "agent_id": 201,
            "agent_name": "Test Agent",
            "board_stage": "monitoring",
            "unit_number": "R324",
            "vehicle_type": "reefer",
            "issue_text": "Coolant leak",
            "report_driver": "Alex Driver",
            "group_name": "Midwest Fleet",
            "report_data": {"issue": "Coolant leak"},
            "workspace_notes": [],
        }
        with db.write_tx(self.dir) as conn:
            case_store._upsert_case_row(conn, self.case)
        self.client = server.app.test_client()

    def _login(self, uid, role):
        token = self.web_security.issue(str(self.dir), uid, "test")
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": uid, "name": f"User {uid}", "role": role}
            sess["web_session_id"] = token
            sess["workspace_csrf"] = "test-csrf"
        return {"X-Workspace-CSRF": "test-csrf"}

    def test_expense_types_endpoint_role_and_crud(self):
        headers = self._login(201, "agent")
        r = self.client.get("/api/workspace/expense-types")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["default_type"], "Shop repair")
        self.assertEqual(body["expense_types"][0], "Shop repair")
        self.assertFalse(body["can_manage"])

        # Non-managers cannot mutate options.
        self.assertEqual(
            self.client.post("/api/workspace/expense-types", json={"name": "Washout"}, headers=headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete("/api/workspace/expense-types", json={"name": "Towing"}, headers=headers).status_code,
            403,
        )

        # Manager (super_admin) CRUD.
        headers = self._login(202, "super_admin")
        r = self.client.get("/api/workspace/expense-types")
        self.assertTrue(r.get_json()["can_manage"])

        # Add custom option.
        r = self.client.post("/api/workspace/expense-types", json={"name": "Washout"}, headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Washout", r.get_json()["expense_types"])

        # Reject duplicate and blank.
        self.assertEqual(
            self.client.post("/api/workspace/expense-types", json={"name": "washout"}, headers=headers).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/workspace/expense-types", json={"name": "   "}, headers=headers).status_code,
            400,
        )

        # Rename custom option.
        r = self.client.patch(
            "/api/workspace/expense-types",
            json={"old_name": "Washout", "new_name": "Trailer Washout"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("Trailer Washout", r.get_json()["expense_types"])
        self.assertNotIn("Washout", r.get_json()["expense_types"])

        # Protect default Shop repair from rename or delete.
        self.assertEqual(
            self.client.patch(
                "/api/workspace/expense-types",
                json={"old_name": "Shop repair", "new_name": "Garage"},
                headers=headers,
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.delete(
                "/api/workspace/expense-types",
                json={"name": "Shop repair"},
                headers=headers,
            ).status_code,
            400,
        )

        # Delete custom option.
        r = self.client.delete(
            "/api/workspace/expense-types",
            json={"name": "Trailer Washout"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Trailer Washout", r.get_json()["expense_types"])

        # Reset defaults.
        r = self.client.put("/api/workspace/expense-types", json={"reset": True}, headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["expense_types"], list(board_order.DEFAULT_EXPENSE_TYPES))

    def test_patch_case_accepts_configured_and_previously_saved_removed_type(self):
        headers = self._login(202, "super_admin")
        r = self.client.post("/api/workspace/expense-types", json={"name": "Washout"}, headers=headers)
        self.assertEqual(r.status_code, 200)

        # Save a case using the newly configured option.
        detail = self.client.get("/api/case?id=exp-api-case-1").get_json()
        r = self.client.patch(
            "/api/workspace/cases/exp-api-case-1",
            json={
                "action": "edit",
                "revision": detail["revision"],
                "fields": {
                    "expenses": [{"id": "exp_1", "type": "Washout", "shop": "Blue Beacon", "amount": "95.50"}],
                    "amount": "95.50",
                    "shop_info": "Blue Beacon",
                },
                "base_fields": {
                    "expenses": [],
                    "amount": "",
                    "shop_info": "",
                },
                "strict_base_fields": True,
            },
            headers=headers,
        )
        self.assertEqual(r.status_code, 200, r.get_json())
        saved_case = r.get_json()["case"]
        self.assertEqual(saved_case["expenses"][0]["type"], "Washout")
        self.assertEqual(saved_case["amount"], "95.50")

        # Manager deletes Washout from options list; editing amount on this historical case must still succeed.
        self.assertEqual(
            self.client.delete("/api/workspace/expense-types", json={"name": "Washout"}, headers=headers).status_code,
            200,
        )
        detail2 = self.client.get("/api/case?id=exp-api-case-1").get_json()
        r2 = self.client.patch(
            "/api/workspace/cases/exp-api-case-1",
            json={
                "action": "edit",
                "revision": detail2["revision"],
                "fields": {
                    "expenses": [{"id": "exp_1", "type": "Washout", "shop": "Blue Beacon", "amount": "105.00"}],
                    "amount": "105.00",
                    "shop_info": "Blue Beacon",
                },
                "base_fields": {
                    "expenses": detail2["edit_base_fields"]["expenses"],
                    "amount": detail2["edit_base_fields"]["amount"],
                    "shop_info": detail2["edit_base_fields"]["shop_info"],
                },
                "strict_base_fields": True,
            },
            headers=headers,
        )
        self.assertEqual(r2.status_code, 200, r2.get_json())
        self.assertEqual(r2.get_json()["case"]["expenses"][0]["type"], "Washout")
        self.assertEqual(r2.get_json()["case"]["amount"], "105.00")

    def test_case_detail_and_workspace_payloads_include_expense_types(self):
        self._login(202, "super_admin")
        for path in ("/api/case?id=exp-api-case-1", "/api/workspace/agents", "/api/workspace/order"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            payload = r.get_json()
            self.assertIn("expense_types", payload, path)
            self.assertEqual(payload["expense_types"][0], "Shop repair")

    def test_patch_case_rejects_untrusted_base_fields_expense_type_bypass(self):
        headers = self._login(202, "super_admin")
        detail = self.client.get("/api/case?id=exp-api-case-1").get_json()
        r = self.client.patch(
            "/api/workspace/cases/exp-api-case-1",
            json={
                "action": "edit",
                "revision": detail["revision"],
                "fields": {
                    "expenses": [{"id": "exp_x", "type": "FakeBypassType", "shop": "Acme", "amount": "20.00"}],
                    "amount": "20.00",
                    "shop_info": "Acme",
                },
                "base_fields": {
                    "expenses": [{"id": "exp_x", "type": "FakeBypassType", "shop": "Acme", "amount": "10.00"}],
                },
            },
            headers=headers,
        )
        self.assertIn(r.status_code, (400, 409), r.get_json())
        self.assertIn("valid expense type", str((r.get_json() or {}).get("error") or "").lower())


if __name__ == "__main__":
    unittest.main()
