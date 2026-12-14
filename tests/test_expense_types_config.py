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


if __name__ == "__main__":
    unittest.main()
