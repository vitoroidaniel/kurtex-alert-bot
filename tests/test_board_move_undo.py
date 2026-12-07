"""Undo is actor-bound, single use and preserves collaboration."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from backend.storage import case_store, db


class BoardMoveUndoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.actor = {"id": 11, "name": "Agent One", "role": "agent"}
        self.other = {"id": 12, "name": "Agent Two", "role": "agent"}
        self.storage = patch.object(case_store, "_storage_dir", return_value=self.dir)
        self.storage.start()
        self.addCleanup(self.storage.stop)
        self.addCleanup(self.tmp.cleanup)
        self.case = {"id": "undo-case", "status": "reported", "source": "workspace",
                     "agent_id": 11, "agent_name": "Agent One", "board_stage": "monitoring",
                     "board_rank": 1000, "unit_number": "123", "issue_text": "Air leak",
                     "report_data": {"issue": "Air leak"}, "workspace_notes": []}
        with db.write_tx(self.dir) as conn:
            case_store._upsert_case_row(conn, self.case)

    def move(self, actor=None, stage="dealer_shop", request_undo=True):
        cur = case_store.get_case("undo-case")
        return case_store.workspace_write(actor or self.actor, {
            "action": "stage", "stage": stage, "board_rank": 2000,
            "revision": case_store.workspace_revision(cur), "request_undo": request_undo
        }, "undo-case")

    def test_undo_preserves_other_agent_note_and_is_single_use(self):
        moved = self.move()
        token = moved["_board_move_undo"]["token"]
        case_store.workspace_write(self.other, {"action": "note", "text": "New note", "file_ids": [],
            "revision": case_store.workspace_revision(moved)}, "undo-case")
        undone = case_store.undo_workspace_move(self.actor, "undo-case", token)
        self.assertEqual(undone["board_stage"], "monitoring")
        self.assertEqual(undone["board_rank"], 1000)
        self.assertEqual(undone["workspace_notes"][0]["text"], "New note")
        self.assertEqual(undone["workspace_history"][-1]["action"], "undo_move")
        with self.assertRaises(ValueError):
            case_store.undo_workspace_move(self.actor, "undo-case", token)

    def test_other_actor_and_expiry(self):
        moved = self.move()
        record = moved["_board_move_undo"]
        with self.assertRaises(PermissionError):
            case_store.undo_workspace_move(self.other, "undo-case", record["token"])
        with patch.object(case_store.time, "time", return_value=record["expires_at"] + 1):
            with self.assertRaises(ValueError):
                case_store.undo_workspace_move(self.actor, "undo-case", record["token"])

    def test_subsequent_move_invalidates_token(self):
        token = self.move()["_board_move_undo"]["token"]
        self.move(self.other, "to_yard", False)
        with self.assertRaises(ValueError):
            case_store.undo_workspace_move(self.actor, "undo-case", token)
        self.assertEqual(case_store.get_case("undo-case")["board_stage"], "to_yard")
