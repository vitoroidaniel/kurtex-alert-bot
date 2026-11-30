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
