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

    def test_two_independent_suppliers_required_for_fallback(self):
        a={"title":"TEST-123 Leveling Valve","url":"https://finditparts.com/products/test-123"}
        b={"title":"TEST-123 Height Control Valve","url":"https://fleetpride.com/products/test-123"}
        self.assertIsNone(engine.corroborate_identity("TEST-123",[a]))
        self.assertEqual(engine.corroborate_identity("TEST-123",[a,b])["confidence"],"corroborated")
        self.assertIsNone(engine.corroborate_identity("TEST-123",[a,{**b,"title":"TEST-123 Oil Filter"}]))

    def test_purge_valve_exact_kit_from_independent_suppliers(self):
        rows=[{"title":"Bendix 800405 AD-9 Soft Seat Purge Valve Kit","url":"https://finditparts.com/products/800405"},
              {"title":"Bendix 800405 AD-9 Air Dryer Purge Valve","url":"https://fleetpride.com/products/800405"}]
        identity=engine.corroborate_identity("800405",rows)
        self.assertIsNotNone(identity)
        self.assertEqual(identity["manufacturer"].lower(),"bendix")
        self.assertIn("Purge Valve",identity["name"])
        self.assertIsNone(engine.corroborate_identity("800405",[rows[0],{**rows[1],"title":"Bendix 8004059 Purge Valve","url":"https://fleetpride.com/products/8004059"}]))

    def test_product_page_exact_purge_valve_kit_is_not_accessory_noise(self):
        html='<script type="application/ld+json">'+json.dumps(product(name="Bendix 800405 AD-9 Purge Valve Kit",mpn="800405",brand="Bendix"))+'</script>'
        rows=engine.matching_products(html,"https://finditparts.com/products/800405","800405","800405")
        self.assertEqual(len(rows),1)
        self.assertEqual(engine.offers(rows)[0]["price_num"],99.5)

    def test_product_metadata_price_recovery(self):
        p=product(offers=None)
        html='<script type="application/ld+json">'+json.dumps(p)+'</script><meta property="og:type" content="product"><meta property="og:title" content="TEST-123 Leveling Valve"><meta property="product:price:amount" content="249.09"><meta property="product:price:currency" content="USD">'
        rows=engine.matching_products(html,URL,"TEST-123")
        self.assertEqual(engine.offers(rows)[0]["price_num"],249.09)

    def test_optional_provider_not_used_without_flags(self):
        import os
        from backend.ai import parts_providers
        with patch.dict(os.environ,{"BRAVE_SEARCH_API_KEY":"test"},clear=True),patch.object(parts_providers,"_extra_request") as req:
            self.assertIsNone(parts_providers.extra_search("images",{"q":"TEST-123"}))
        req.assert_not_called()

    def test_brave_image_normalization(self):
        import os
        from backend.ai import parts_providers
        data={"results":[{"title":"TEST-123 Valve","url":URL,"properties":{"url":"https://cdn.example/image.jpg"},"thumbnail":{"src":"https://cdn.example/thumb.jpg"}}]}
        with patch.dict(os.environ,{"BRAVE_SEARCH_API_KEY":"test","PARTS_BRAVE_SEARCH":"1"},clear=True),patch.object(parts_providers,"_extra_request",return_value=data):
            result=parts_providers.extra_search("images",{"q":"TEST-123"})
        self.assertEqual(result["images"][0]["imageUrl"],"https://cdn.example/image.jpg")

    def test_page_cache_deduplicates_fetch(self):
        from backend.ai import parts_page_cache,parts_visual_search
        with patch.object(parts_visual_search,"_download",return_value=(b"<html/>","https://finditparts.com/test-cache")) as dl:
            parts_page_cache.fetch("https://finditparts.com/test-cache",supplier_only=True)
            parts_page_cache.fetch("https://finditparts.com/test-cache",supplier_only=True)
        dl.assert_called_once()

    def test_maintenance_disabled_does_not_claim(self):
        import os
        from backend.storage import parts_catalog_maintenance as maintenance
        with patch.dict(os.environ,{"PARTS_ENGINE_MAINTENANCE":"0"}),patch.object(maintenance,"claim") as claim:
            maintenance.run_worker()
        claim.assert_not_called()


class MaintenanceLeaseTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from backend.storage import db
        self.temp=tempfile.TemporaryDirectory()
        self.env=patch.dict("os.environ",{"DATA_DIR":self.temp.name,"PARTS_MAINTENANCE_DAILY_LIMIT":"2"})
        self.env.start()
        db.close_all_connections()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(db.close_all_connections)

    def test_lease_daily_cap_and_preservation(self):
        from backend.storage import parts_catalog_maintenance as maintenance,parts_manual_store as parts,db
        one=parts.create_part({"part_number":"LEASE-001","name":"Leveling Valve"})
        two=parts.create_part({"part_number":"LEASE-002","name":"Leveling Valve"})
        first=maintenance.claim()
        self.assertIsNotNone(first)
        self.assertIsNone(maintenance.claim())
        db.close_all_connections()
        self.assertIsNone(maintenance.claim())
        maintenance.finish(first[0],first[1],"needs_photo")
        second=maintenance.claim()
        self.assertNotEqual(first[0],second[0])
        maintenance.finish(second[0],second[1],"ok")
        self.assertIsNone(maintenance.claim())
        self.assertIsNotNone(parts.get_part(one["id"]))
        self.assertIsNotNone(parts.get_part(two["id"]))
