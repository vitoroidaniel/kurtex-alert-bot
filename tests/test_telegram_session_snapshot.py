import hashlib
import pickle
from pathlib import Path
import tempfile
import unittest

from backend.core.telegram_session_snapshot import read_snapshot, session_json


class TelegramSessionSnapshotTests(unittest.TestCase):
    def assert_imports(self, data):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "telegram_report_sessions.pickle"
            encoded = pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL)
            path.write_bytes(encoded)
            return read_snapshot(path, hashlib.sha256(encoded).hexdigest())

    def test_legacy_user_drafts_and_conversation_steps_keep_exact_values(self):
        users = {101: {"report": {"unit_number": "123", "comments": "Moldova — test", "files": []}}}
        conversations = {"kurtex_telegram_report_v1": {(101, 101): 0}}
        self.assertEqual(self.assert_imports({"user_data": users, "conversations": conversations}),
                         (users, conversations))

    def test_unknown_persistence_domains_fail_instead_of_dropping_data(self):
        with self.assertRaisesRegex(ValueError, "unmapped persistence domain"):
            self.assert_imports({"user_data": {}, "conversations": {}, "bot_data": {"unused": 2}})

    def test_rejects_pickle_objects_without_instantiating_them(self):
        with self.assertRaisesRegex(pickle.UnpicklingError, "plain data"):
            self.assert_imports({"user_data": {101: Path("not-plain")}, "conversations": {}})

    def test_changed_snapshot_cannot_be_imported(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "telegram_report_sessions.pickle"
            path.write_bytes(pickle.dumps({"user_data": {}, "conversations": {}}))
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                read_snapshot(path, "0" * 64)

    def test_json_encoding_rejects_data_that_would_silently_change(self):
        for data in ({"draft": (1, 2)}, {"draft": {1: "unit"}}, {"draft": float("nan")}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                session_json(data)
