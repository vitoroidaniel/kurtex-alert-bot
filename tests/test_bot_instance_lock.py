import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from bot_app.instance_lock import acquire

@unittest.skipUnless(os.name=="posix","POSIX file lock required")
class BotLockTests(unittest.TestCase):
    def test_duplicate_polling_rejected_and_restart_allowed(self):
        with tempfile.TemporaryDirectory() as folder:
            first=acquire(folder)
            self.assertTrue(first)
            try:
                self.assertIsNone(acquire(folder))
            finally:first.close()
            second=acquire(folder)
            self.assertTrue(second)
            second.close()

    def test_failure_closed_in_production(self):
        with tempfile.TemporaryDirectory() as folder:
            invalid=Path(folder)/"file"
            invalid.write_text("not a directory")
            self.assertIsNone(acquire(invalid,required=True))
            self.assertIs(acquire(invalid,required=False),True)
