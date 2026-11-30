import tempfile
import unittest
from unittest.mock import patch
from backend import web_remember_grants as grants

class RememberGrantTests(unittest.TestCase):
    def test_uid_binding_rotation_and_revocation(self):
        with tempfile.TemporaryDirectory() as path:
            token=grants.issue(path,123)
            self.assertTrue(grants.active(path,123,token))
            self.assertFalse(grants.consume(path,456,token))
            self.assertTrue(grants.consume(path,123,token))
            self.assertFalse(grants.consume(path,123,token))
            next_token=grants.issue(path,123)
            grants.revoke(path,123,next_token)
            self.assertFalse(grants.active(path,123,next_token))

    def test_expiry(self):
        with tempfile.TemporaryDirectory() as path:
            with patch("backend.web_remember_grants.time.time",return_value=1000):
                token=grants.issue(path,123)
            with patch("backend.web_remember_grants.time.time",return_value=1000+grants.TTL):
                self.assertFalse(grants.active(path,123,token))
                self.assertFalse(grants.consume(path,123,token))
