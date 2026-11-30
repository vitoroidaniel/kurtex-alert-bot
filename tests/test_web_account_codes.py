import tempfile
import unittest
from backend.web_account_codes import issue_code, consume_code

class WebAccountCodesTest(unittest.TestCase):
    def test_one_use_and_account_binding(self):
        with tempfile.TemporaryDirectory() as path:
            code = issue_code(path, 123)
            self.assertIsNone(consume_code(path, code, 456))
            self.assertEqual(consume_code(path, code, 123), 123)
            self.assertIsNone(consume_code(path, code))

    def test_new_code_replaces_old(self):
        with tempfile.TemporaryDirectory() as path:
            first = issue_code(path, 123)
            second = issue_code(path, 123)
            self.assertIsNone(consume_code(path, first))
            self.assertEqual(consume_code(path, second), 123)

    def test_short_code_and_case_insensitive_paste(self):
        from backend.web_account_codes import CODE_LENGTH, ALPHABET
        with tempfile.TemporaryDirectory() as path:
            code = issue_code(path, 123)
            self.assertEqual(len(code), CODE_LENGTH)
            self.assertTrue(all(c in ALPHABET for c in code))
            self.assertEqual(consume_code(path, code[:5].lower() + "-" + code[5:].lower()), 123)

    def test_expiry_and_persistent_message_cleanup(self):
        from unittest.mock import patch
        from backend.web_account_codes import track_message, due_messages, forget_message
        with tempfile.TemporaryDirectory() as path:
            with patch("backend.web_account_codes.time.time", return_value=1000):
                code = issue_code(path, 123)
                track_message(path, 123, 456)
                self.assertEqual(due_messages(path), [])
            with patch("backend.web_account_codes.time.time", return_value=1301):
                self.assertIsNone(consume_code(path, code))
                self.assertEqual(due_messages(path), [(123, 456)])
                forget_message(path, 123, 456)
                self.assertEqual(due_messages(path), [])
