"""Case autosave must not replace concurrent or unrelated historical fields."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from backend.storage import case_store, db


class CaseAutosaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        storage = patch.object(case_store, "_storage_dir", return_value=self.dir)
        storage.start()
        self.addCleanup(storage.stop)
        self.actor = {"id": 11, "name": "Agent One", "role": "agent"}
        self.other = {"id": 12, "name": "Agent Two", "role": "agent"}
        self.case = {"id": "autosave-case", "status": "reported", "source": "workspace",
                     "agent_id": 11, "agent_name": "Agent One", "board_stage": "monitoring",
                     "unit_number": "123", "issue_text": "Air leak",
                     "vehicle_type": "truck", "load_type": "", "setpoint": "35",
                     "current_temp": "37", "temp_recorder": "Yes",
                     "report_driver": "Original", "amount": "450$", "shop_info": "Shop",
                     "report_data": {"issue": "Air leak"}, "workspace_notes": []}
        with db.write_tx(self.dir) as conn:
            case_store._upsert_case_row(conn, self.case)

    def edit(self, fields, base=None, revision=None, actor=None):
        current = case_store.get_case("autosave-case")
        snapshot = case_store.workspace_edit_base(current)
        return case_store.workspace_write(actor or self.actor, {
            "action": "edit", "fields": fields,
            "base_fields": base if base is not None else {k: snapshot[k] for k in fields},
            "strict_base_fields": True,
            "revision": revision if revision is not None else case_store.workspace_revision(current)
        }, "autosave-case")

    def test_unrelated_edit_preserves_historical_expenses_and_temperature(self):
        changed = self.edit({"report_driver": "Updated"})
        self.assertEqual(changed["amount"], "450$")
        self.assertEqual(changed["shop_info"], "Shop")
        self.assertEqual(changed["setpoint"], "35")
        self.assertEqual(changed["current_temp"], "37")
        self.assertEqual(changed["temp_recorder"], "Yes")

    def test_stale_nonoverlapping_edits_merge(self):
        revision = case_store.workspace_revision(case_store.get_case("autosave-case"))
        self.edit({"report_driver": "Updated"}, actor=self.other)
        changed = self.edit({"issue_text": "Air line leak"}, {"issue_text": "Air leak"}, revision)
        self.assertEqual(changed["report_driver"], "Updated")
        self.assertEqual(changed["issue_text"], "Air line leak")

    def test_same_field_conflict_rejected_even_with_current_revision(self):
        self.edit({"report_driver": "Updated"}, actor=self.other)
        with self.assertRaises(ValueError):
            self.edit({"report_driver": "Overwrite"}, {"report_driver": "Original"})
        self.assertEqual(case_store.get_case("autosave-case")["report_driver"], "Updated")

    def test_missing_base_field_rejected(self):
        with self.assertRaises(ValueError):
            self.edit({"report_driver": "Overwrite"}, {})

    def test_equipment_change_from_stale_revision_rejected(self):
        revision = case_store.workspace_revision(case_store.get_case("autosave-case"))
        self.edit({"report_driver": "Updated"}, actor=self.other)
        with self.assertRaises(ValueError):
            self.edit({"vehicle_type": "reefer"}, {"vehicle_type": "truck"}, revision)

    def test_explicit_cost_removal_requires_confirmation(self):
        with self.assertRaises(ValueError):
            self.edit({"amount": ""})
        self.assertEqual(case_store.get_case("autosave-case")["amount"], "450$")
