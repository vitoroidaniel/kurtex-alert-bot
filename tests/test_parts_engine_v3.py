import json
import os
import unittest
from unittest.mock import patch
from backend.ai import parts_engine_v3 as engine, parts_providers as providers


def page(*products):
    return '<html><head><script type="application/ld+json">'+json.dumps({"@graph":list(products)})+'</script></head></html>'


class PartsEngineV3Tests(unittest.TestCase):
    def test_matching_product_node_not_first_recommendation(self):
        wrong={"@type":"Product","name":"Oil Filter","mpn":"TEST-002","image":"https://shop.example/wrong.jpg"}
        right={"@type":"Product","name":"Height Control Valve","mpn":"TEST-001","image":"https://shop.example/right.jpg"}
        result=engine.extract_product_images(page(wrong,right),"https://shop.example/product/valve","TEST-001","Leveling Valve")
        self.assertEqual([r["image_url"] for r in result],["https://shop.example/right.jpg"])
        self.assertEqual(result[0]["verification"],"source_matched")
        self.assertIn("TEST-001",result[0]["title"])

    def test_conflicting_mpn_and_wrong_component_are_rejected(self):
        wrong={"@type":"Product","name":"TEST-001 Leveling Valve","mpn":"TEST-002","sku":"TEST-001","image":"https://shop.example/valve.jpg"}
        self.assertEqual(engine.extract_product_images(page(wrong),"https://shop.example/product/valve","TEST-001","Leveling Valve"),[])
        wrong["mpn"]="TEST-001";wrong["name"]="Oil Filter"
        self.assertEqual(engine.extract_product_images(page(wrong),"https://shop.example/product/filter","TEST-001","Leveling Valve"),[])

    def test_generic_og_image_never_auto_matches(self):
        html='<title>TEST-001 Leveling Valve</title><meta property="og:image" content="https://shop.example/banner.jpg">'
        self.assertEqual(engine.extract_product_images(html,"https://shop.example/product/valve","TEST-001","Leveling Valve"),[])

    def test_cloudflare_normalizes_documented_response(self):
        data={"items":[{"url":"https://shop.example/product/valve","title":"Valve","description":"TEST-001","imageUrl":"https://shop.example/valve.jpg"},
                       {"url":"http://127.0.0.1/private","title":"bad"}]}
        with patch.dict(os.environ,{"PARTS_CF_SEARCH":"1","CLOUDFLARE_ACCOUNT_ID":"a"*32,"CLOUDFLARE_API_TOKEN":"test","PARTS_CF_SEARCH_PROVIDER":"ceramic"},clear=True),patch("backend.storage.parts_intelligence_store.cache_get",return_value=None),patch("backend.storage.parts_intelligence_store.cache_put"),patch.object(providers,"reserve_search_request",return_value=True),patch.object(providers,"_request",return_value=(data,"ok")) as req:
            rows,status=providers.cloudflare_web("TEST-001")
        self.assertEqual(status,"ok")
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["image_url"],"https://shop.example/valve.jpg")
        self.assertEqual(req.call_args.args[1]["options"]["gateway"]["id"],"default")
        self.assertEqual(req.call_args.args[1]["provider"],"ceramic")

    def test_reject_private_preview_urls(self):
        self.assertFalse(providers.public_https("https://127.0.0.1/image.png"))
        self.assertFalse(providers.public_https("https://metadata.internal/image.png"))
        self.assertFalse(providers.public_https("https://[::1]/image.png"))

    def test_web_provider_contract_is_used_by_web_not_image_search(self):
        from backend.ai import parts_ai_lookup as old
        rows=[{"url":"https://shop.example/product/valve","title":"TEST-001 valve"}]
        with patch.object(engine,"enabled",return_value=True),patch.object(providers,"cloudflare_configured",return_value=True),patch.object(providers,"cloudflare_web",return_value=(rows,"ok")):
            self.assertEqual(old.search_part_web("TEST-001"),(rows,"cloudflare_web"))

    def test_paid_search_stops_at_limit(self):
        with patch.dict(os.environ,{"PARTS_CF_SEARCH":"1","CLOUDFLARE_ACCOUNT_ID":"a"*32,"CLOUDFLARE_API_TOKEN":"test"},clear=True),patch("backend.storage.parts_intelligence_store.cache_get",return_value=None),patch.object(providers,"reserve_search_request",return_value=False),patch.object(providers,"_request") as req:
            self.assertEqual(providers.cloudflare_web("TEST-001"),([],"daily_limit"))
            req.assert_not_called()

    def test_billable_provider_disabled_without_explicit_opt_in(self):
        with patch.dict(os.environ,{"CLOUDFLARE_ACCOUNT_ID":"a"*32,"CLOUDFLARE_API_TOKEN":"test"},clear=True),patch.object(providers,"_request") as req:
            self.assertEqual(providers.cloudflare_web("TEST-001"),([],"not_configured"))
            req.assert_not_called()

    def test_product_page_can_accept_without_vision(self):
        from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
        from backend.storage import parts_visual_store as registry
        p={"image_url":"https://shop.example/valve.jpg","source_url":"https://shop.example/product/valve","title":"TEST-001 Leveling Valve","verification":"source_matched","_evidence":"mpn"}
        with patch.object(old,"confirmed_identity",return_value=None),patch.object(registry,"get_gallery",return_value=None),patch.object(registry,"save_gallery") as save,patch.object(registry,"snapshot",return_value=None),patch.object(engine,"page_images",return_value=[p]),patch.object(visual,"prepare_image",return_value=(b"jpeg","digest",300,300)),patch.object(visual,"inspect_image") as vision:
            result=engine.search("TEST-001","Leveling Valve","",[],[{"url":p["source_url"]}])
        self.assertEqual(len(result),1)
        vision.assert_not_called()
        save.assert_called_once()

    def test_empty_lookup_preserves_gallery_and_previews_are_not_saved(self):
        from backend.ai import parts_ai_lookup as old
        from backend.storage import parts_visual_store as registry
        previous=[{"image_url":"https://shop.example/old.jpg"}]
        preview={"image_url":"https://shop.example/new.jpg","source_url":"https://shop.example/product/valve","title":"TEST-001 Leveling Valve"}
        review=[]
        with patch.object(old,"confirmed_identity",return_value=None),patch.object(registry,"get_gallery",return_value=previous),patch.object(registry,"save_gallery") as save,patch.object(registry,"snapshot",return_value=None),patch.object(engine,"page_images",return_value=[]),patch.object(engine,"image_previews",return_value=[preview]),patch("backend.ai.parts_visual_search._public_address",return_value="8.8.8.8"):
            result=engine.search("TEST-001","Leveling Valve","",[],force=True,review=review)
        self.assertEqual(result,previous)
        self.assertEqual(review[0]["verification"],"unverified")
        save.assert_not_called()

    def test_product_metadata_exact_page_path_without_code_in_title(self):
        html='<title>Height Control Valve</title><meta property="og:type" content="product"><meta property="og:image" content="https://shop.example/valve.jpg">'
        self.assertEqual(len(engine.extract_product_images(html,"https://shop.example/product/test-001","TEST-001","Leveling Valve")),1)
        self.assertEqual(engine.extract_product_images(html,"https://shop.example/product/test-002","TEST-001","Leveling Valve"),[])

    def test_image_search_recovers_supplier_page_before_review(self):
        from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
        from backend.storage import parts_visual_store as registry
        p={"image_url":"https://shop.example/valve.jpg","source_url":"https://shop.example/product/test-001","title":"TEST-001 Leveling Valve","verification":"source_matched","_evidence":"mpn"}
        def load(url,*args):
            return [p] if url==p["source_url"] else []
        review=[]
        with patch.object(old,"confirmed_identity",return_value=None),patch.object(registry,"get_gallery",return_value=None),patch.object(registry,"save_gallery") as save,patch.object(registry,"snapshot",return_value=None),patch.object(engine,"page_images",side_effect=load),patch.object(engine,"image_previews",return_value=[p]),patch.object(visual,"prepare_image",return_value=(b"jpeg","digest",300,300)):
            result=engine.search("TEST-001","Leveling Valve","",[],[{"url":"https://shop.example/other"}],review=review)
        self.assertEqual(len(result),1)
        self.assertEqual(review,[])
        save.assert_called_once()

    def test_exact_supplier_preview_auto_selected_without_vision(self):
        from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
        from backend.storage import parts_visual_store as registry
        p={"image_url":"https://cdn.example/valve.jpg","source_url":"https://finditparts.com/products/test-001","title":"TEST-001 Leveling Valve"}
        with patch.object(old,"confirmed_identity",return_value=None),patch.object(visual,"prepare_image",return_value=(b"jpeg","digest",300,300)),patch.object(visual,"inspect_image") as vision,patch.object(registry,"snapshot",return_value=None):
            result=engine.select_supplier_previews("TEST-001","Leveling Valve","",[p])
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["verification"],"source_matched")
        vision.assert_not_called()

    def test_marketplace_wrong_component_and_near_number_not_auto_selected(self):
        from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
        base={"image_url":"https://cdn.example/valve.jpg","source_url":"https://finditparts.com/products/test-001","title":"TEST-001 Leveling Valve"}
        wrong=[{**base,"title":"TEST-001 Oil Filter"},{**base,"title":"TEST-0019 Leveling Valve"},{**base,"source_url":"https://ebay.com/itm/test-001"},{**base,"title":"Leveling Valve compatible with TEST-001"}]
        with patch.object(old,"confirmed_identity",return_value=None),patch.object(visual,"prepare_image") as loader:
            self.assertEqual(engine.select_supplier_previews("TEST-001","Leveling Valve","",wrong),[])
            loader.assert_not_called()

    def test_correlated_supplier_images_without_exact_slug(self):
        from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
        from backend.storage import parts_visual_store as registry
        p={"image_url":"https://cdn.example/valve.jpg","source_url":"https://finditparts.com/products/valve","title":"TEST-001 Leveling Valve"}
        q={**p,"source_url":"https://fleetpride.com/parts/valve"}
        with patch.object(old,"confirmed_identity",return_value=None),patch.object(visual,"prepare_image",return_value=(b"jpeg","same-pixels",300,300)),patch.object(registry,"snapshot",return_value=None),patch.object(visual,"inspect_image") as vision:
            self.assertEqual(engine.select_supplier_previews("TEST-001","Leveling Valve","",[p]),[])
            self.assertEqual(len(engine.select_supplier_previews("TEST-001","Leveling Valve","",[p,q])),1)
        vision.assert_not_called()

    def test_supplier_preview_fallback_persists_automatically(self):
        from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
        from backend.storage import parts_visual_store as registry
        p={"image_url":"https://cdn.example/valve.jpg","source_url":"https://finditparts.com/products/test-001","title":"TEST-001 Leveling Valve"}
        review=[]
        with patch.object(old,"confirmed_identity",return_value=None),patch.object(registry,"get_gallery",return_value=None),patch.object(registry,"save_gallery") as save,patch.object(registry,"snapshot",return_value=None),patch.object(engine,"page_images",return_value=[]),patch.object(engine,"image_previews",return_value=[p]),patch.object(visual,"prepare_image",return_value=(b"jpeg","digest",300,300)):
            result=engine.search("TEST-001","Leveling Valve","",[],review=review)
        self.assertEqual(len(result),1)
        self.assertEqual(review,[])
        self.assertTrue(save.call_args.kwargs["durable"])
