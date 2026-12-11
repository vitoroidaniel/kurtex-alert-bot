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

    def test_product_metadata_offer_exact_only(self):
        from backend.ai import parts_intelligence as intel
        url="https://finditparts.com/products/test-123"
        html='<meta property="og:type" content="product"><meta property="og:title" content="TEST-123 Leveling Valve"><meta property="product:price:amount" content="149.00"><meta property="product:price:currency" content="USD">'
        rows=intel.matching_products(html,url,"TEST-123")
        self.assertEqual(intel.offers(rows)[0]["price_num"],149)
        self.assertEqual(intel.matching_products(html,url,"TEST-1234"),[])
        self.assertEqual(intel.matching_products(html.replace('content="product"','content="website"'),url,"TEST-123"),[])
        conflict=html+'<script type="application/ld+json">{"@type":"Product","mpn":"OTHER-123","name":"Other Valve"}</script>'
        self.assertEqual(intel.matching_products(conflict,url,"TEST-123"),[])

    def test_confirmed_details_are_separate_from_ai(self):
        from backend.storage import parts_intelligence_store as store
        item={"part_number":"REVIEW-123","name":"Valve","manufacturer":"Example","summary":"Manager reviewed","specs":[{"label":"Port","value":"1/4 NPT"}]}
        store.confirm_details(item,"manager",["specs"])
        self.assertEqual(store.confirmed_details("REVIEW-123","Valve","Example"),{"specs":item["specs"]})
        with self.assertRaises(ValueError):
            store.confirm_details(item,"manager",["price_quotes"])
