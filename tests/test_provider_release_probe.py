import unittest
from types import SimpleNamespace
from backend.infrastructure.provider_release_probe import verify
class ProbeTests(unittest.TestCase):
    def test_checks_do_not_create_acceptance_evidence(self):
        tg=SimpleNamespace(get_me=lambda:{"id":123,"username":"fixture"})
        store=SimpleNamespace(ready=lambda:True)
        ai=SimpleNamespace(configured=lambda:True,_cf_ai=lambda *a,**k:"KURTEX_PROBE_OK")
        redis=SimpleNamespace(client=SimpleNamespace(ping=lambda:True))
        def search(**kwargs):return [{"title":"fixture"}],"fixture"
        r=verify(tg,store,ai,search,redis,"fixture")
        self.assertTrue(r["passed"])
        self.assertFalse(r["runtime_providers_verified"])
        self.assertEqual(len(r["checks"]),5)
        r=verify(tg,store,ai,lambda **kw:([],"unavailable"),redis,"wrong")
        self.assertFalse(r["passed"])
        self.assertFalse(r["checks"]["telegram_identity"]["passed"])
        self.assertFalse(r["checks"]["parts_image_search"]["passed"])
