import unittest
from backend.ai.parts.discovery import merge_results,sufficient_discovery,canonical_url
from backend.storage.parts_supplier_registry import domain_for
class DiscoveryTests(unittest.TestCase):
    def test_single_cloudflare_hit_cannot_stop_discovery(self):
        rows=[{"title":"TEST-123 Valve","url":"https://finditparts.com/products/test-123"}]
        self.assertFalse(sufficient_discovery("TEST-123","Valve",rows))
    def test_tracking_urls_deduped(self):
        url="https://finditparts.com/products/test-123"
        rows=merge_results("TEST-123","Valve",[{"url":url+"?utm_source=google","title":"TEST-123 Valve"},{"url":url+"?srsltid=abc","image_url":"https://cdn.example/photo.jpg"}])
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["image_url"],"https://cdn.example/photo.jpg")
    def test_domain_boundary(self):
        self.assertEqual(domain_for("https://www.anythingtruck.com/product"),"anythingtruck.com")
        self.assertIsNone(domain_for("https://anythingtruck.com.evil.example/product"))
        self.assertEqual(canonical_url("https://example.com/p?id=123&utm_source=x"),"https://example.com/p?id=123")
