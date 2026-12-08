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
            result = v.verify_candidates("40010140","Automatic Slack Adjuster","Haldex",[photo("Haldex 40010140 Slack Adjuster","good.jpg")],loader=lambda url:(b"image","hash",500,500),vision=lambda *args:answer,cache_get=lambda key:None,cache_put=lambda *args:None)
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
        invalid["source_url"] = "https://example.com/products/40010140"
        missing_id = {**invalid, "source_url":"https://www.finditparts.com/products/other"}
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
