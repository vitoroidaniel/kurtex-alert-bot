"""Production Live Board storage tests: normalized tables, fractional rank, field-level atomic merge, and delta stream."""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from backend.storage import case_store, db


class LiveBoardProductionStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.patch_dir = patch.object(case_store, "_storage_dir", return_value=self.data_dir)
        self.patch_dir.start()
        self.addCleanup(self.patch_dir.stop)
        self.daniel = {"id": 101, "name": "Daniel V.", "role": "super_admin", "username": "danielv"}
        self.max_agent = {"id": 102, "name": "Max R.", "role": "agent", "username": "maxr"}
        with db.write_tx(self.data_dir) as conn:
            for person in (self.daniel, self.max_agent):
                conn.execute(
                    "INSERT INTO users(id,name,username,role) VALUES (?,?,?,?)",
                    (person["id"], person["name"], person["username"], person["role"]),
                )
        self.case = case_store.workspace_write(
            self.daniel,
            {
                "id": "CASE-8501",
                "request_id": "req-8501",
                "driver": "Marques M.",
                "unit_number": "R391",
                "issue": "Fuel pump pressure loss",
                "vehicle_type": "truck",
                "priority": "high",
                "target_agent": {"id": 102, "name": "Max R.", "username": "maxr"},
            },
        )

    def test_batch_case_read_preserves_missing_ids_and_deduplicates(self):
        with patch.object(db, "read_conn", wraps=db.read_conn) as read:
            result = case_store.get_cases_by_ids(["CASE-8501", "missing", "CASE-8501"])
            self.assertEqual(set(result), {"CASE-8501"})
            self.assertEqual(result["CASE-8501"], case_store.get_case("CASE-8501"))
            self.assertEqual(read.call_count, 2)  # one batched read, one reference read
        with patch.object(db, "read_conn") as read:
            self.assertEqual(case_store.get_cases_by_ids([]), {})
            read.assert_not_called()

    def test_v2_cursor_indexes_are_present(self):
        with db.read_conn(self.data_dir) as conn:
            names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertTrue({"idx_cases_history_cursor", "idx_cases_active_reported_cursor",
                             "idx_case_notes_cursor", "idx_case_files_category_cursor"}.issubset(names))
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='live_board_schema_version'").fetchone()[0], "7")

    def test_concurrent_retries_of_move_commit_once_and_stale_move_conflicts(self):
        cursor = db.get_latest_event_cursor(self.data_dir)
        payload = {
            "action": "stage", "stage": "dealer_shop",
            "revision": case_store.workspace_revision(self.case),
            "operation_id": "a" * 32, "operation_fingerprint": "one",
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(
                lambda _: case_store.workspace_write(self.max_agent, payload, "CASE-8501"), range(2)
            ))
        self.assertEqual(first, second)
        self.assertEqual(first["board_stage"], "dealer_shop")
        self.assertEqual([e["event_type"] for e in db.get_events_since(cursor, data_dir=self.data_dir)], ["stage"])
        with self.assertRaisesRegex(ValueError, "another change"):
            case_store.workspace_write(self.max_agent, {**payload, "operation_fingerprint": "two"}, "CASE-8501")
        with self.assertRaisesRegex(ValueError, "report changed"):
            case_store.workspace_write(self.max_agent, {
                **payload, "stage": "", "operation_id": "b" * 32, "operation_fingerprint": "two",
                "allow_concurrent_move": True,
            }, "CASE-8501")

    def test_two_clients_see_one_close_and_done_export_checks_current_role(self):
        from api import server
        from api.routes import workspace_board

        manager, agent = server.app.test_client(), server.app.test_client()
        for client, actor in ((manager, self.daniel), (agent, self.max_agent)):
            with client.session_transaction() as session:
                session["user"] = dict(actor)
                session["workspace_csrf"] = "csrf-for-test"
        url = "/api/workspace/cases/CASE-8501"
        payload = {"action": "close", "revision": case_store.workspace_revision(self.case),
                   "operation_id": "c" * 32}
        roles = {"super_admin": ["cases"], "agent": ["cases"]}
        stored_users = {a["id"]: a for a in (self.daniel, self.max_agent)}
        with patch.object(server, "DATA_DIR", self.data_dir), patch.object(
            server, "_load_role_permissions", return_value=roles
        ), patch.object(workspace_board, "get_user", side_effect=lambda uid: stored_users[int(uid)]):
            headers = {"X-Workspace-CSRF": "csrf-for-test"}
            cursor = db.get_latest_event_cursor(self.data_dir)
            self.assertEqual(manager.patch(url, json=payload, headers=headers).status_code, 200)
            self.assertEqual(manager.patch(url, json=payload, headers=headers).status_code, 200)
            self.assertEqual([e["event_type"] for e in db.get_events_since(cursor, data_dir=self.data_dir)], ["close"])
            export_url = "/api/workspace/done-export"
            self.assertEqual(agent.get(export_url).status_code, 403)
            with manager.get(export_url) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, "text/csv")
                self.assertIn("R391", response.get_data(as_text=True))

    def test_normalized_columns_and_event_stream_sync(self):
        cursor0 = db.get_latest_event_cursor(self.data_dir)
        self.assertGreater(cursor0, 0)
        rev = case_store.workspace_revision(self.case)
        updated = case_store.workspace_write(
            self.max_agent,
            {
                "action": "edit",
                "revision": rev,
                "fields": {"shop_info": "TA Petro Joplin #42", "amount": "450.00", "pickup": "Chicago, IL", "delivery": "Dallas, TX"},
            },
            "CASE-8501",
        )
        note_rev = case_store.workspace_revision(updated)
        case_store.workspace_write(
            self.max_agent,
            {"action": "note", "revision": note_rev, "text": "Parts ordered @danielv", "file_ids": []},
            "CASE-8501",
        )
        with db.read_conn(self.data_dir) as conn:
            row = conn.execute(
                "SELECT priority, vehicle_type, shop_info, amount, pickup, delivery, notes_count FROM cases WHERE id='CASE-8501'"
            ).fetchone()
            note_rows = conn.execute("SELECT author_name, body FROM case_notes WHERE case_id='CASE-8501'").fetchall()
        self.assertEqual(row["priority"], "high")
        self.assertEqual(row["vehicle_type"], "truck")
        self.assertEqual(row["shop_info"], "TA Petro Joplin #42")
        self.assertEqual(row["amount"], "450.00")
        self.assertEqual(row["pickup"], "Chicago, IL")
        self.assertEqual(row["delivery"], "Dallas, TX")
        self.assertEqual(row["notes_count"], 1)
        self.assertEqual(len(note_rows), 1)
        self.assertEqual(note_rows[0]["body"], "Parts ordered @danielv")

        events = db.get_events_since(cursor0, data_dir=self.data_dir)
        self.assertEqual([e["event_type"] for e in events], ["edit", "note"])

    def test_fractional_rank_single_row_update(self):
        ranked = case_store.workspace_write(
            self.max_agent,
            {"action": "rank", "board_rank": 1500.5},
            "CASE-8501",
        )
        self.assertEqual(ranked["board_rank"], 1500.5)
        with db.read_conn(self.data_dir) as conn:
            row = conn.execute("SELECT board_rank FROM cases WHERE id='CASE-8501'").fetchone()
        self.assertEqual(float(row["board_rank"]), 1500.5)

    def test_field_level_atomic_merge_prevents_false_conflicts(self):
        base_case = case_store.get_case("CASE-8501")
        shared_rev = case_store.workspace_revision(base_case)

        # Agent Max updates shop_info + amount first
        case_store.workspace_write(
            self.max_agent,
            {
                "action": "edit",
                "revision": shared_rev,
                "fields": {"shop_info": "Love's #210", "amount": "310.00"},
                "base_fields": {"shop_info": "", "amount": ""},
            },
            "CASE-8501",
        )

        # Manager Daniel concurrently saves pickup + delivery using the older revision,
        # which succeeds cleanly because pickup & delivery were untouched!
        merged = case_store.workspace_write(
            self.daniel,
            {
                "action": "edit",
                "revision": shared_rev,
                "fields": {"pickup": "Detriot, MI", "delivery": "Atlanta, GA"},
                "base_fields": {"pickup": "", "delivery": ""},
            },
            "CASE-8501",
        )
        self.assertEqual(merged["shop_info"], "Love's #210")
        self.assertEqual(merged["amount"], "310.00")
        self.assertEqual(merged["pickup"], "Detriot, MI")
        self.assertEqual(merged["delivery"], "Atlanta, GA")

        # However, if someone tries to overwrite shop_info using the stale base value "", it is rejected!
        with self.assertRaises(ValueError):
            case_store.workspace_write(
                self.daniel,
                {
                    "action": "edit",
                    "revision": shared_rev,
                    "fields": {"shop_info": "Stale Shop Override"},
                    "base_fields": {"shop_info": ""},
                },
                "CASE-8501",
            )

    def test_presence_draft_preview_and_modular_workspace_routes(self):
        import uuid
        from backend.storage.board_presence import heartbeat, snapshot
        from api import server

        heartbeat(
            str(uuid.uuid4()),
            22,
            "Max R.",
            "editing",
            "CASE-8501",
            "issue",
            self.data_dir,
            draft="Fuel pump pressure loss",
        )
        heartbeat(
            str(uuid.uuid4()),
            33,
            "Andrei P.",
            "editing",
            "CASE-8472",
            "note",
            self.data_dir,
            draft="Adding Thermo King dispatch...",
        )
        snap = snapshot(11, self.data_dir)
        self.assertEqual(snap["online"], 2)
        self.assertEqual(snap["editing"], 2)
        self.assertEqual(len(snap["peers"]), 2)
        drafts = {p["name"]: p["draft"] for p in snap["peers"]}
        self.assertEqual(drafts["Max R."], "Fuel pump pressure loss")
        self.assertEqual(drafts["Andrei P."], "Adding Thermo King dispatch...")
        self.assertTrue(callable(getattr(server, "api_workspace_board", None)))
        self.assertTrue(callable(getattr(server, "api_workspace_write", None)))

    def test_unassigned_jbs_plant_case_and_strict_id_note_role_resolution(self):
        from backend.storage import user_store
        from api import server

        jbs_case = case_store.workspace_write(
            self.daniel,
            {
                "id": "CASE-8601",
                "request_id": "req-8601",
                "driver": "JBS Driver",
                "unit_number": "R701",
                "issue": "Reefer alarm A12 at dock",
                "vehicle_type": "reefer",
                "priority": "high",
                "load_type": "JBS Load",
                "board_stage": "jbs_plant",
                "unassigned": True,
                "target_agent": None,
            },
        )
        self.assertIsNone(jbs_case["agent_id"])
        self.assertEqual(jbs_case["board_stage"], "jbs_plant")

        # Duplicate first names ("Daniel") with different Telegram IDs and roles
        with db.write_tx(self.data_dir) as conn:
            conn.execute(
                "INSERT INTO users(id,name,username,role) VALUES (?,?,?,?)",
                (201, "Daniel", "dan_dev", "developer"),
            )
            conn.execute(
                "INSERT INTO users(id,name,username,role) VALUES (?,?,?,?)",
                (202, "Daniel", "dan_agent", "agent"),
            )
        patch_user_dir = patch.object(user_store, "_storage_dir", return_value=self.data_dir)
        patch_user_dir.start()
        self.addCleanup(patch_user_dir.stop)

        normalized = server._normalize_case_notes([
            {"id": "n1", "author": "Daniel", "author_id": "201", "author_role": "agent", "text": "Dev note"},
            {"id": "n2", "author": "Daniel", "author_id": "202", "text": "Agent note"},
        ])
        self.assertEqual(normalized[0]["author_role"], "developer")
        self.assertEqual(normalized[1]["author_role"], "agent")


if __name__ == "__main__":
    unittest.main()
