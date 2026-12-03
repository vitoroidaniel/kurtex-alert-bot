"""PostgreSQL runtime must not trust a stale privileged cookie."""
from unittest import TestCase
from backend.domains.authorization import effective_role


class AuthorizationPolicyTests(TestCase):
    def test_removed_account_has_no_access(self):
        self.assertEqual(effective_role({"id": 12, "role": "developer"}, lambda _: None, strict=True),
                         "unauthorized")

    def test_persisted_role_overrides_cookie(self):
        self.assertEqual(effective_role({"id": 12, "role": "developer"}, lambda _: {"role": "agent"}, strict=True),
                         "agent")

    def test_missing_identity_has_no_access(self):
        self.assertEqual(effective_role({}, lambda _: {"role": "developer"}, strict=True),
                         "unauthorized")
