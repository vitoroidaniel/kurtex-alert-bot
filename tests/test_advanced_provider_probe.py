import unittest
from types import SimpleNamespace
from backend.infrastructure.advanced_provider_probe import verify
class AdvancedProbeTests(unittest.TestCase):
    def test_acceptance_not_promoted(self):
        ai=SimpleNamespace(_cf_ai=lambda *a,**k:"KURTEX_ACCEPTANCE_OK")
        embed=lambda x:[[1.0]+[0.0]*1023 for _ in x]
        enrich=lambda **kw:{"ai_used":True,"draft":{"part_number":"K041771BXW","summary":"fixture"}}
        report=verify(ai,embed,enrich)
        self.assertTrue(report["passed"]);self.assertFalse(report["runtime_providers_verified"])
        self.assertFalse(verify(ai,lambda x:[],enrich)["passed"])
