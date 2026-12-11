import json
import unittest
from unittest.mock import patch
from backend.ai import parts_intelligence as engine
from backend.storage import parts_intelligence_store as store

URL="https://finditparts.com/products/test-123"

def product(**kwargs):
    return {"@type":"Product","name":"TEST-123 Leveling Valve","mpn":"TEST-123","brand":{"name":"Example"},
            "offers":{"@type":"Offer","price":"99.50","priceCurrency":"USD","availability":"https://schema.org/InStock"},**kwargs}

def parse(*products):
    html='<script type="application/ld+json">'+json.dumps({"@graph":list(products)})+'</script>'
    return engine.matching_products(html,URL,"TEST-123")

class IntelligenceTests(unittest.TestCase):
    def test_exact_product_not_first_related_item(self):
        rows=parse(product(mpn="TEST-999"),product())
        self.assertEqual(len(rows),1)
        self.assertEqual(engine.resolve_identity("TEST-123",rows)["manufacturer"],"Example")
        self.assertEqual(engine.offers(rows)[0]["price_num"],99.5)

    def test_no_price_from_non_usd_or_ranges(self):
        self.assertEqual(engine.offers(parse(product(offers={"@type":"Offer","price":"100","priceCurrency":"CAD"}))),[])
        self.assertEqual(engine.offers(parse(product(offers={"@type":"AggregateOffer","lowPrice":"100","priceCurrency":"USD"}))),[])

    def test_no_unrelated_codes_as_cross_reference(self):
        rows=parse(product(sku="SHOP-999",additionalProperty=[{"name":"Cross-reference","value":"ALT-123,ALT-456"},{"name":"Weight","value":"1000"},{"name":"OEM","value":"OTHER-900"}]))
        refs=engine.cross_references("TEST-123",rows)
        self.assertEqual({r["part_number"] for r in refs},{"ALT-123","ALT-456"})
        self.assertTrue(all(r["source_url"]==URL for r in refs))

    def test_conflicting_identity_requires_review(self):
        rows=parse(product(),product(name="TEST-123 Oil Filter"))
        self.assertIsNone(engine.resolve_identity("TEST-123",rows))

    def test_wrong_mpn_and_accessory_rejected(self):
        self.assertEqual(parse(product(mpn="TEST-1234"),product(name="Leveling Valve compatible with TEST-123")),[])

    def test_cache_and_feedback_roundtrip(self):
        store.cache_put("test-intelligence","sample",{"rows":[1]})
        self.assertEqual(store.cache_get("test-intelligence","sample"),{"rows":[1]})
        store.feedback("TEST-123","Leveling Valve","Example","https://cdn.example/photo.jpg","rejected","manager")
        self.assertIn("https://cdn.example/photo.jpg",store.rejected("TEST-123","Leveling Valve","Example"))
        store.feedback("TEST-123","Leveling Valve","Example","https://cdn.example/photo.jpg","approved","manager")
        self.assertNotIn("https://cdn.example/photo.jpg",store.rejected("TEST-123","Leveling Valve","Example"))

    def test_history_source_and_day(self):
        rows=parse(product())
        store.record_evidence("TEST-123","Leveling Valve","Example",engine.offers(rows),[])
        data=store.evidence("TEST-123","Leveling Valve","Example")
        self.assertEqual(data["price_history"][0]["price_num"],99.5)
        self.assertEqual(data["price_history"][0]["currency"],"USD")
