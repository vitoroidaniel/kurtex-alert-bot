import unittest
from unittest.mock import patch

from backend.ai import parts_visual_search as v


def photo(title, url, **extra):
    return {"title": title, "image_url": "https://cdn.example.com/"+url,
            "source_url": "https://www.finditparts.com/products/40010140",
            "source": "FinditParts", **extra}


class VisualV2Tests(unittest.TestCase):
    def test_domain_boundaries(self):
        self.assertTrue(v.supplier_host("https://catalog.haldex.com/product"))
        self.assertFalse(v.supplier_host("https://haldex.com.evil.example/product"))
        self.assertFalse(v.supplier_host("https://evil.example/haldex.com"))

    def test_private_addresses_blocked(self):
        with patch.object(v.socket, "getaddrinfo", return_value=[(0,0,0,"",("127.0.0.1",443))]):
            with self.assertRaises(ValueError):
                v._public_address("example.com",443)

    def test_wrong_pixels_rejected_even_with_matching_title(self):
        wrong = photo("Haldex 40010140 Slack Adjuster", "wrong.jpg")
        good = photo("Haldex 40010140 Slack Adjuster", "good.jpg", _structured=True)
        duplicate = photo("Haldex 40010140 Slack Adjuster", "duplicate.jpg")
        invalid = photo("Haldex 400101400 Slack Adjuster", "400101400.jpg")
        def load(url):
            label = b"dog" if "wrong" in url else b"part"
            return label, label.hex(), 500, 500
        result = v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[wrong,good,duplicate,invalid],loader=load,vision=lambda data,name: "wrong" if data==b"dog" else "match",cache_get=lambda key: None,cache_put=lambda *args: None)
        self.assertEqual(result,[{k: val for k,val in {**good,"thumbnail_url":good["image_url"]}.items() if k!="_structured"}])

    def test_uncertain_or_unavailable_model_never_accepted(self):
        for answer in ("uncertain",None):
            result = v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[{**photo("Haldex 40010140 Slack Adjuster","good.jpg"),"source_url":"https://www.finditparts.com/products/sku-123"}],loader=lambda url:(b"image","hash",500,500),vision=lambda *args:answer,cache_get=lambda key:None,cache_put=lambda *args:None)
            self.assertEqual(result,[])

    def test_cached_verdict_reuses_model(self):
        result = v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[photo("Haldex 40010140 Slack Adjuster","good.jpg")],loader=lambda url:(b"image","hash",500,500),vision=lambda *args:self.fail("Should use cached verdict"),cache_get=lambda key:"match",cache_put=lambda *args:None)
        self.assertEqual(len(result),1)

    def test_structured_conflicting_mpn_rejected(self):
        from backend.ai import parts_ai_lookup as old
        with patch.object(v,"_download",return_value=(b"<html></html>","https://haldex.com/product")), patch.object(old,"_extract_product_ld",return_value={"mpn":"9999","name":"40010140 Slack Adjuster","images":["https://cdn.example.com/good.jpg"]}):
            self.assertEqual(v.structured_supplier_photos("https://haldex.com/product","40010140","Slack Adjuster","Haldex"),[])

    def test_search_result_requires_supplier_product_identity(self):
        invalid = photo("Haldex 40010140 Slack Adjuster","good.jpg")
        invalid["source_url"] = "https://www.ebay.com/products/40010140"
        missing_id = {**invalid, "source_url":"https://www.finditparts.com/products/other", "title":"Haldex 40010140"}
        for p in (invalid,missing_id):
            self.assertEqual(v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[p],loader=lambda *args:self.fail("Must reject before download")),[])

    def test_prepare_image_normalizes_and_hashes(self):
        from PIL import Image
        import io
        raw = io.BytesIO()
        Image.new("RGBA",(640,480),(40,100,140,255)).save(raw,format="PNG")
        with patch.object(v,"_download",return_value=(raw.getvalue(),"https://cdn.example.com/p.png")):
            jpeg,digest,w,h=v.prepare_image("https://cdn.example.com/p.png")
            self.assertEqual((w,h),(640,480))
            self.assertEqual(len(digest),64)
            self.assertTrue(jpeg.startswith(b"\xff\xd8"))

    def test_model_response_contract(self):
        import json
        import os
        import io
        from unittest.mock import MagicMock
        response=MagicMock()
        response.__enter__.return_value=io.BytesIO(json.dumps({"success":True,"result":{"answer":"MATCH"}}).encode())
        with patch.dict(os.environ,{"CLOUDFLARE_ACCOUNT_ID":"test","CLOUDFLARE_API_TOKEN":"test"}), patch.object(v.urllib.request,"urlopen",return_value=response) as call:
            self.assertEqual(v.inspect_image(b"test","Slack Adjuster"),"match")
            payload=json.loads(call.call_args.args[0].data)
            self.assertEqual(payload["task"],"query")
            self.assertEqual(payload["image"],"data:image/jpeg;base64,dGVzdA==")
            self.assertFalse(payload["stream"])


    def test_conflicting_spline_and_voltage(self):
        self.assertTrue(v.spec_conflict("28 spline adjuster","10 spline adjuster"))
        self.assertTrue(v.spec_conflict("24V motor","12 volt motor"))
        self.assertFalse(v.spec_conflict("28 spline adjuster","automatic slack adjuster"))

    def test_raw_search_image_is_not_passed_to_vision(self):
        from backend.storage import parts_visual_store as registry
        candidate=photo("Haldex 40010140 Slack Adjuster","wrong.jpg")
        with patch.object(registry,"get_gallery",return_value=None), patch.object(v,"discover_supplier_photos",return_value=[]), patch.dict("os.environ",{"SERPER_API_KEY":""}), patch.object(v,"verify_candidates",return_value=[]) as verify:
            self.assertEqual(v.search("40010140","Slack Adjuster","Haldex",[candidate]),[])
            self.assertEqual(verify.call_args.args[3],[candidate])

    def test_forced_empty_refresh_invalidates_mutable_gallery(self):
        from backend.storage import parts_visual_store as registry
        with patch.object(registry,"get_gallery",return_value=[photo("Haldex 40010140 Slack Adjuster","old.jpg")]), patch.object(v,"discover_supplier_photos",return_value=[]), patch.dict("os.environ",{"SERPER_API_KEY":""}), patch.object(v,"verify_candidates",return_value=[]), patch.object(registry,"invalidate_gallery") as invalidate:
            self.assertEqual(len(v.search("40010140","Slack Adjuster","Haldex",[],force=True)),1)
            invalidate.assert_not_called()

    def test_gallery_cache_bypasses_search(self):
        from backend.storage import parts_visual_store as registry
        with patch.object(registry,"get_gallery",return_value=[{"image_url":"https://example.com/a.jpg"}]), patch.object(v,"discover_supplier_photos",side_effect=AssertionError("No lookup on cache hit")):
            self.assertEqual(len(v.search("40010140","Slack Adjuster","Haldex",[])),1)


    def test_snapshot_is_opt_in_and_checksum_checked(self):
        import os
        import tempfile
        import io
        import hashlib
        from backend.storage import parts_visual_store as registry
        from backend.storage import db
        data=b"mock JPEG"
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ,{"DATA_DIR":temp,"PARTS_VISUAL_COPY_DOMAINS":"","KURTEX_S3_ENABLED":"1"}):
            db.close_all_connections()
            try:
                with patch.object(registry.attachment_bucket,"_verified_put") as put:
                    self.assertIsNone(registry.snapshot(data,"https://haldex.com/products/40010140"))
                    put.assert_not_called()
                    with patch.dict(os.environ,{"PARTS_VISUAL_COPY_DOMAINS":"haldex.com"}):
                        self.assertIsNone(registry.snapshot(data,"https://haldex.com.evil.example/part"))
                        key=registry.snapshot(data,"https://haldex.com/products/40010140")
                        self.assertEqual(key,hashlib.sha256(data).hexdigest())
                        self.assertEqual(registry.snapshot(data,"https://haldex.com/products/40010140"),key)
                        put.assert_called_once()
                        with patch.object(registry.attachment_bucket,"client") as client, patch.object(registry.attachment_bucket,"bucket",return_value="mock"):
                            client.return_value.get_object.return_value={"Body":io.BytesIO(data)}
                            self.assertEqual(registry.read_asset(key),data)
                            client.return_value.get_object.return_value={"Body":io.BytesIO(b"wrong")}
                            self.assertIsNone(registry.read_asset(key))
            finally:
                db.close_all_connections()


    def test_source_bound_image_during_vision_outage(self):
        p=photo("Haldex 40010140 Slack Adjuster","good.jpg",_structured=True,_explicit_identity=True)
        kwargs=dict(loader=lambda url:(b"image","hash",500,500),cache_get=lambda key:None,cache_put=lambda *args:None)
        out=v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],vision=lambda *args:None,**kwargs)
        self.assertEqual(out[0]["verification"],"source_matched")
        self.assertEqual(v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],vision=lambda *args:"wrong",**kwargs),[])

    def test_legacy_fallback_excludes_unrelated_or_new_rows(self):
        from backend.storage import parts_visual_store as g
        item={"part_number":"40010140","name":"Haldex Automatic Slack Adjuster","manufacturer":"Haldex","created_at":"2026-12-01 10:00:00","photos":[photo("Haldex 40010140 Slack Adjuster","good.jpg"),photo("Purina Dog Food","dog.jpg")]}
        with patch.dict("os.environ",{"PARTS_VISUAL_LEGACY_CUTOFF":"2026-12-08 16:10:00"}):
            self.assertEqual(len(g.legacy_source_matches(item)),1)
            self.assertEqual(g.legacy_source_matches({**item,"created_at":"2026-12-08 16:20:00"}),[])


    def test_supplier_internal_sku_url_accepts_vision_matched_photo(self):
        p={**photo("Haldex 40010140 Automatic Slack Adjuster","good.jpg"),"source_url":"https://www.finditparts.com/products/internal-789"}
        kwargs=dict(loader=lambda url:(b"image","hash",500,500),cache_get=lambda key:None,cache_put=lambda *args:None)
        self.assertEqual(len(v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[p],vision=lambda *args:"match",**kwargs)),1)
        for verdict in ("wrong","uncertain",None):
            self.assertEqual(v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[p],vision=lambda *args:verdict,**kwargs),[])

    def test_structured_product_without_mpn_has_source_evidence(self):
        from backend.ai import parts_ai_lookup as old
        product={"_product_seen":True,"name":"Haldex 40010140 Automatic Slack Adjuster","brand":"Haldex","images":["https://cdn.example.com/good.jpg"]}
        with patch.object(v,"_download",return_value=(b"<html></html>","https://haldex.com/product/sku-123")),patch.object(old,"_extract_product_ld",return_value=product):
            p=v.structured_supplier_photos("https://haldex.com/product/sku-123","40010140","Automatic Slack Adjuster","Haldex")
            self.assertTrue(p[0]["_explicit_identity"])

    def test_short_queries_find_exact_product_candidate(self):
        from backend.ai import parts_ai_lookup as old
        hit={"title":"Haldex 40010140 Automatic Slack Adjuster","imageUrl":"https://cdn.example.com/good.jpg","thumbnailUrl":"https://cdn.example.com/thumb.jpg","link":"https://www.finditparts.com/products/internal-789"}
        with patch.dict("os.environ",{"SERPER_API_KEY":"test"}),patch.object(old,"_serper_post",return_value={"images":[hit,{**hit,"title":"Purina dog food","imageUrl":"https://cdn.example.com/dog.jpg"}]}):
            out=v.image_discovery("40010140","Automatic Slack Adjuster","Haldex")
            self.assertEqual(len(out),1)
            self.assertEqual(out[0]["image_url"],hit["imageUrl"])


    def test_html_exact_title_and_image_alt_recover_product(self):
        html=b"""<html><head><title>Haldex 40010140 Automatic Slack Adjuster</title></head><body>
        <img src="https://cdn.example.com/good.jpg" alt="Haldex 40010140 Slack Adjuster">
        <img src="https://cdn.example.com/dog.jpg" alt="Purina Dog Food">
        <img src="https://cdn.example.com/other.jpg" alt="Haldex 400101400 Slack Adjuster">
        </body></html>"""
        with patch.object(v,"_download",return_value=(html,"https://haldex.com/product/sku123")):
            result=v.structured_supplier_photos("https://haldex.com/product/sku123","40010140","Automatic Slack Adjuster","Haldex")
        self.assertEqual([p["image_url"] for p in result],["https://cdn.example.com/good.jpg"])
        self.assertTrue(result[0]["_explicit_identity"])

    def test_thumbnail_recovery_uses_only_inspected_bytes(self):
        p={**photo("Haldex 40010140 Slack Adjuster","blocked.jpg"),"thumbnail_url":"https://cdn.example.com/thumb.jpg"}
        def loader(url):
            if "blocked" in url:
                raise ValueError("blocked CDN")
            return b"image","hash",500,500
        result=v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],loader=loader,vision=lambda *args:"match",cache_get=lambda key:None,cache_put=lambda *args:None)
        self.assertEqual(result[0]["image_url"],p["thumbnail_url"])


    def test_exact_price_requires_matching_product_explicit_usd_offer(self):
        import json
        product={"@type":"Product","mpn":"40010140","name":"Haldex 40010140 Slack Adjuster","brand":"Haldex","offers":{"@type":"Offer","price":"115.00","priceCurrency":"USD"}}
        url="https://haldex.com/product/sku-1"
        for p,expected in [(product,1),({**product,"mpn":"9999"},0),({**product,"offers":{"@type":"Offer","price":"22.00"}},0),({**product,"offers":{"@type":"AggregateOffer","lowPrice":"22","priceCurrency":"USD"}},0)]:
            html=('<script type="application/ld+json">'+json.dumps(p)+'</script>').encode()
            with patch.object(v,"_download",return_value=(html,url)):
                quotes=v.exact_supplier_quotes("40010140","Slack Adjuster","Haldex",source_urls=[url])
                self.assertEqual(len(quotes),expected)
                if expected:self.assertEqual(quotes[0]["price_num"],115.0)


    def test_open_web_exact_product_with_visual_confirmation(self):
        p={**photo("Haldex Automatic Slack Adjuster","good.jpg"),"source_url":"https://independent-truck-shop.example/products/40010140"}
        kwargs=dict(loader=lambda url:(b"image","hash",500,500),cache_get=lambda key:None,cache_put=lambda *args:None)
        self.assertEqual(len(v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[p],vision=lambda *args:"match",**kwargs)),1)
        self.assertEqual(v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[p],vision=lambda *args:None,**kwargs),[])

    def test_supplier_exact_listing_fallback_never_overrides_wrong_verdict(self):
        p=photo("Haldex 40010140 Slack Adjuster","good.jpg")
        kwargs=dict(loader=lambda url:(b"image","hash",500,500),cache_get=lambda key:None,cache_put=lambda *args:None)
        self.assertEqual(v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],vision=lambda *args:None,**kwargs)[0]["verification"],"source_matched")
        self.assertEqual(v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],vision=lambda *args:"wrong",**kwargs),[])


    def test_parallel_search_considers_images_even_when_supplier_results_exist(self):
        from backend.storage import parts_visual_store as registry
        supplier=photo("Haldex 40010140 Slack Adjuster","supplier.jpg",_structured=True,_explicit_identity=True)
        image=photo("Haldex 40010140 Slack Adjuster","image.jpg")
        with patch.dict("os.environ",{"SERPER_API_KEY":"test"}), patch.object(registry,"get_gallery",return_value=None), patch.object(registry,"save_gallery") as save, patch.object(v,"discover_supplier_photos",return_value=[supplier]), patch.object(v,"image_discovery",return_value=[image]), patch.object(v,"verify_candidates",return_value=[supplier,image]) as verify:
            self.assertEqual(v.search("40010140","Slack Adjuster","Haldex",[]),[supplier,image])
            self.assertEqual(verify.call_args.args[3],[supplier,image])
            self.assertTrue(verify.call_args.kwargs["prefer_source"])
            save.assert_called_once()

    def test_exact_structured_supplier_photo_does_not_require_live_vision(self):
        p=photo("Haldex 40010140 Slack Adjuster","good.jpg",_structured=True,_explicit_identity=True)
        kwargs=dict(loader=lambda url:(b"image","hash",500,500),vision=lambda *args:self.fail("Exact source evidence is sufficient"),cache_put=lambda *args:None,prefer_source=True)
        self.assertEqual(v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],cache_get=lambda key:None,**kwargs)[0]["verification"],"source_matched")
        self.assertEqual(v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],cache_get=lambda key:"wrong",**kwargs),[])

    def test_structured_exact_page_slug_recovers_image_without_sku_in_title(self):
        from backend.ai import parts_ai_lookup as old
        product={"_product_seen":True,"name":"Haldex Automatic Slack Adjuster","brand":"Haldex","images":["https://cdn.example.com/good.jpg"]}
        url="https://haldex.com/product/40010140"
        with patch.object(v,"_download",return_value=(b"<html></html>",url)),patch.object(old,"_extract_product_ld",return_value=product):
            result=v.structured_supplier_photos(url,"40010140","Slack Adjuster","Haldex")
            self.assertEqual(len(result),1)
            self.assertTrue(result[0]["_explicit_identity"])


    def test_exact_supplier_listing_uses_source_evidence_even_with_internal_sku(self):
        p={**photo("Haldex 40010140 Automatic Slack Adjuster","good.jpg"),"source_url":"https://www.finditparts.com/products/internal-789"}
        kwargs=dict(loader=lambda url:(b"image","hash",500,500),vision=lambda *args:self.fail("Exact source match should not need AI"),cache_put=lambda *args:None,prefer_source=True)
        result=v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],cache_get=lambda key:None,**kwargs)
        self.assertEqual(result[0]["verification"],"source_matched")
        self.assertEqual(v.verify_candidates("40010140","Slack Adjuster","Haldex",[p],cache_get=lambda key:"wrong",**kwargs),[])
        self.assertEqual(v.verify_candidates("40010140","10 Spline Slack Adjuster","Haldex",[{**p,"title":"Haldex 40010140 28 Spline Slack Adjuster"}],cache_get=lambda key:None,**kwargs),[])


    def test_recovery_checks_candidates_beyond_first_batch(self):
        candidates = [photo("Haldex 40010140 Slack Adjuster", "candidate-%d.jpg" % i) for i in range(10)]
        def load(url):
            if not url.endswith("candidate-9.jpg"):
                raise ValueError("Image unavailable")
            return b"good", "good", 500, 500
        result = v.verify_candidates("40010140", "Slack Adjuster", "Haldex", candidates,
            loader=load, vision=lambda *args:"match", cache_get=lambda key:None,
            cache_put=lambda *args:None)
        self.assertEqual([p["image_url"] for p in result], [candidates[9]["image_url"]])

    def test_serper_retries_bad_request_with_minimal_query(self):
        import io
        import json
        from urllib.error import HTTPError
        from unittest.mock import MagicMock
        from backend.ai import parts_ai_lookup as old
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(b'{"images":[]}')
        err = HTTPError("https://google.serper.dev/images", 400, "bad request", {}, io.BytesIO(b'{"message":"invalid parameter"}'))
        with patch.object(old.urllib.request, "urlopen", side_effect=[err,response]) as call:
            self.assertEqual(old._serper_post("images", {"q":"40010140", "num":20}, "test"), {"images":[]})
            self.assertEqual(json.loads(call.call_args.args[0].data), {"q":"40010140"})

    def test_quota_failure_uses_secondary_without_retrying_primary(self):
        import io
        from urllib.error import HTTPError
        from backend.ai import parts_ai_lookup as old
        err = HTTPError("https://google.serper.dev/images", 400, "bad request", {}, io.BytesIO(b'{"message":"Not enough credits"}'))
        result = {"images":[{"imageUrl":"https://example.com/part.jpg"}]}
        with patch.object(old.urllib.request, "urlopen", side_effect=err) as call, patch.object(old,"_secondary_search",return_value=result):
            self.assertEqual(old._serper_post("images", {"q":"40010140"}, "test"), result)
            call.assert_called_once()

    def test_provider_error_is_not_an_empty_success(self):
        import io
        from urllib.error import HTTPError
        from backend.ai import parts_ai_lookup as old
        err = HTTPError("https://google.serper.dev/search", 400, "bad request", {}, io.BytesIO(b'{"message":"Not enough credits"}'))
        with patch.object(old.urllib.request, "urlopen", side_effect=err), patch.object(old,"_secondary_search",return_value=None):
            self.assertEqual(old._serper_post("search", {"q":"40010140"}, "test"), {"_provider_error":"quota"})


    def test_unverified_review_is_separate_from_automatic_matching(self):
        from backend.ai import parts_ai_lookup as old
        hit={"title":"Haldex 40010140","imageUrl":"https://cdn.example.com/part.jpg",
             "thumbnailUrl":"https://cdn.example.com/thumb.jpg","link":"https://example.com/product/40010140"}
        review=[]
        with patch.dict("os.environ",{"SERPER_API_KEY":"test"}), patch.object(old,"_serper_post",return_value={"images":[hit]}):
            accepted=v.image_discovery("40010140","Automatic Slack Adjuster","Haldex",review=review)
        self.assertEqual(accepted,[])
        self.assertEqual(len(review),1)
        self.assertEqual(review[0]["verification"],"unverified")

    def test_review_rejects_unsafe_urls_and_conflicting_specs(self):
        p=photo("Haldex 40010140 28 Spline Slack Adjuster","good.jpg")
        self.assertIsNone(v.review_candidate(p,"40010140","10 Spline Slack Adjuster","Haldex"))
        self.assertIsNone(v.review_candidate({**p,"image_url":"javascript:alert(1)"},"40010140","Slack Adjuster","Haldex"))

    def test_accepted_source_slug_identity_survives_final_product_filter(self):
        from backend.ai import parts_ai_lookup as old
        p={**photo("Haldex Automatic Slack Adjuster","good.jpg"),"source_url":"https://independent-truck-shop.example/products/40010140"}
        out=v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[p],
            loader=lambda url:(b"image","hash",500,500),vision=lambda *args:"match",
            cache_get=lambda key:None,cache_put=lambda *args:None)
        self.assertEqual(len(old.filter_product_photos(out,"40010140","Automatic Slack Adjuster","Haldex")),1)
