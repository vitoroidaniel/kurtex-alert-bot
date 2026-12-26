import json
import os
import tempfile
import unittest
from unittest.mock import patch

from api import server as api_server
from backend.storage import db as kurtex_db
from backend.storage import parts_manual_store as pm_store


class PartsManualTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_data_dir = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = self.tmp.name
        kurtex_db.close_all_connections()
        pm_store._INIT_PATHS.clear()
        api_server.app.config["TESTING"] = True
        self.client = api_server.app.test_client()

    def tearDown(self):
        kurtex_db.close_all_connections()
        pm_store._INIT_PATHS.clear()
        if self._old_data_dir is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = self._old_data_dir
        self.tmp.cleanup()

    def _login(self, uid="101", role="super_admin", name="Manager Dan"):
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": int(uid), "name": name, "role": role, "username": "dan"}

    def test_mechanical_reference_import_is_database_authoritative(self):
        from pathlib import Path
        from backend.storage.document_state import DocumentState, StateImportError
        root=Path(self.tmp.name)
        seed=root/"mechanical-reference.json"
        items=[{"id":"air-1","name":"Air spring","cat":"air","what":"Suspension component"}]
        seed.write_text(json.dumps(items),encoding="utf-8")
        with patch.object(api_server,"DATA_DIR",root), patch.object(api_server,"AI_PARTS_FILE",seed):
            self.assertEqual(api_server._read_ai_parts_manual(),items)
            seed.unlink()
            self.assertEqual(api_server._read_ai_parts_manual(),items)
            store=DocumentState(root,"mechanical-reference",seed,list,required_source=True)
            with store.edit() as rows:
                rows[0]["name"]="Air suspension spring"
            self.assertEqual(api_server._read_ai_parts_manual()[0]["name"],"Air suspension spring")
            with self.assertRaises(StateImportError):
                DocumentState(root,"missing-reference",seed,list,required_source=True).read()

    def test_confirmed_part_identity_and_wrong_photo_rejection(self):
        from backend.ai import parts_ai_lookup as lookup
        cases = {
            "S-25395": "Leveling Valve", "171.H105": "Leveling Valve",
            "SA40010211": "Slack Adjuster", "SAK043197": "Slack Adjuster",
            "YC260305M": "Double Spring",
            "RP8005-H12-M12": "Brake Chamber Fitting with Spring",
        }
        for pn, name in cases.items():
            with self.subTest(pn=pn):
                self.assertEqual(lookup.confirmed_identity(pn, "Oil Filter")[0], name)
                self.assertEqual(pm_store.get_verified_identity(pn)[0], name)
                bad = {"title": pn+" Oil Filter", "image_url":"https://example.com/filter.jpg",
                       "source_url":"https://finditparts.com/products/"+pn}
                self.assertFalse(lookup.photo_matches_product(bad,pn,"Oil Filter"))
                self.assertFalse(lookup.exact_identity_evidence(pn,[{"title":bad["title"],"url":bad["source_url"]}],name))
                item = pm_store.create_part({"part_number":pn,"name":"Oil Filter"})
                self.assertEqual(item["name"],name)
        self.assertFalse(lookup.confirmed_identity("SAK0431979","Oil Filter"))

    def test_missing_exact_evidence_does_not_call_ai(self):
        from backend.ai import parts_ai_lookup as lookup
        with patch.object(lookup,"search_part_web",return_value=([{"title":"Unrelated Oil Filter","url":"https://example.com/filter"}],"serper")), \
             patch.object(lookup,"search_part_shopping",return_value=([],"serper")), \
             patch.object(lookup,"search_part_images",return_value=([],"serper")):
            result=lookup.enrich_part_with_ai(part_number="XUNKNOWN123",identity_only=True,
                ai_fn=lambda *a,**k:self.fail("AI must not run without exact evidence"))
        self.assertFalse(result["identity_resolved"])
        self.assertEqual(result["draft"]["name"],"XUNKNOWN123")

    def test_startup_preserves_conflicting_historical_identity(self):
        pm_store.init()
        with kurtex_db.write_tx() as db:
            db.execute("INSERT INTO parts_manual_items(id,part_number,part_number_norm,name,summary) VALUES(?,?,?,?,?)",
                       ("legacy-identity","S-25395","s25395","Oil Filter","Historical text"))
        pm_store._INIT_PATHS.clear()
        item=pm_store.get_part("legacy-identity")
        self.assertEqual(item["name"],"Oil Filter")
        self.assertEqual(item["summary"],"Historical text")

    def test_empty_ai_draft_cannot_erase_existing_fields(self):
        item=pm_store.create_part({"part_number":"800405","name":"Bendix Purge Valve","manufacturer":"Bendix",
            "category":"air","summary":"Existing catalog description","estimated_price":"$249",
            "specs":[{"label":"Voltage","value":"12V"}]})
        result=pm_store.update_part(item["id"],{"name":"800405","manufacturer":"","category":"other",
            "summary":"Exact product identity not yet verified. Confirm against the manufacturer or supplier catalog.",
            "estimated_price":"","specs":[]})
        for key in ("name","manufacturer","category","summary","estimated_price","specs"):
            self.assertEqual(result[key],item[key])
        with kurtex_db.read_conn() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM parts_identity_archive WHERE part_id=?",(item["id"],)).fetchone())

    def test_identity_refresh_preserves_missing_technical_fields(self):
        item=pm_store.create_part({"part_number":"800405","name":"Bendix Purge Valve","manufacturer":"Bendix",
            "category":"air","summary":"Existing description","estimated_price":"$249",
            "specs":[{"label":"Voltage","value":"12V"}]})
        result=pm_store.reidentify_part(item["id"],item,{"name":"Bendix AD-9 Purge Valve Kit","manufacturer":"Bendix"})
        self.assertIsNotNone(result)
        for key in ("summary","estimated_price","specs","category"):
            self.assertEqual(result[key],item[key])

    def test_rejected_photo_refresh_preserves_raw_saved_gallery(self):
        photo={"image_url":"https://example.com/valve.jpg","source_url":"https://finditparts.com/800405","title":"800405 Purge Valve"}
        item=pm_store.create_part({"part_number":"800405","name":"Purge Valve","photos":[photo]})
        updated=pm_store.refresh_dynamic_fields(item["id"],item,{"photos":[{"image_url":"https://example.com/filter.jpg","source_url":"https://finditparts.com/filter","title":"Other filter"}]})
        self.assertEqual(updated["photos"],item["photos"])

    def test_starts_empty_and_supports_crud_and_fuzzy_search(self):
        self._login("101", "super_admin", "Manager Dan")
        r = self.client.get("/api/parts-manual")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["items"], [])

        created = self.client.post("/api/parts-manual", json={
            "part_number": "W01-358-9781",
            "name": "Firestone Air Spring 9781",
            "manufacturer": "Firestone",
            "category": "air",
            "location": "Drive axle suspension",
            "oem_numbers": ["1R12-603", "AS9781", "C81-1013"],
            "compatibility": "Freightliner Cascadia, Kenworth T680",
            "summary": "Heavy-duty rolling lobe air spring for rear drive suspension.",
            "how_it_works": "Supports axle load and maintains ride height with compressed air.",
            "symptoms": ["Leaning chassis", "Audible air leak"],
            "checks": ["Compare ride height left vs right", "Soap-test fittings"],
            "recommended_action": "Replace damaged air spring and verify ride height.",
            "specs": [{"label": "Extended Height", "value": "23.0 in"}, {"label": "Type", "value": "Rolling Lobe"}],
            "photos": [
                {"image_url": "https://example.com/air1.jpg", "source_url": "https://finditparts.com/9781", "title": "Firestone W01-358-9781"},
                {"image_url": "https://example.com/air2.jpg", "source_url": "https://fleetpride.com/9781", "title": "Firestone W01-358-9781 Side view"},
            ],
            "keywords": "airbag suspension bellows",
        })
        self.assertEqual(created.status_code, 201)
        part = created.get_json()["item"]
        pid = part["id"]
        self.assertEqual(part["part_number"], "W01-358-9781")
        self.assertEqual(len(part["photos"]), 2)

        # Normalized part number lookup (no dashes)
        s1 = self.client.get("/api/parts-manual?q=w013589781").get_json()["items"]
        self.assertEqual([x["id"] for x in s1], [pid])

        # Cross-reference OEM number lookup
        s2 = self.client.get("/api/parts-manual?q=1r12603").get_json()["items"]
        self.assertEqual([x["id"] for x in s2], [pid])

        # Typo-tolerant lookup ("fireston" / "bellowz")
        s3 = self.client.get("/api/parts-manual?q=fireston").get_json()["items"]
        self.assertEqual([x["id"] for x in s3], [pid])

        # Category filter excludes mismatch
        s4 = self.client.get("/api/parts-manual?category=reefer").get_json()["items"]
        self.assertEqual(s4, [])

        # Regular user cannot delete manager's part, but can add & delete own part
        self._login("202", "agent", "Agent Sam")
        del_denied = self.client.delete(f"/api/parts-manual/{pid}")
        self.assertEqual(del_denied.status_code, 403)

        own = self.client.post("/api/parts-manual", json={
            "part_number": "286171",
            "name": "Bendix AD-9 Purge Valve Kit",
            "manufacturer": "Bendix",
            "category": "air",
        })
        self.assertEqual(own.status_code, 201)
        own_id = own.get_json()["item"]["id"]
        self.assertEqual(self.client.delete(f"/api/parts-manual/{own_id}").status_code, 200)

        # Manager can update & delete
        self._login("101", "super_admin", "Manager Dan")
        upd = self.client.put(f"/api/parts-manual/{pid}", json={"location": "Rear drive axle"})
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()["item"]["location"], "Rear drive axle")
        self.assertEqual(self.client.delete(f"/api/parts-manual/{pid}").status_code, 200)

    def test_ai_enrich_combines_web_images_and_structured_ai_output(self):
        self._login("101", "super_admin", "Manager Dan")
        fake_web = ([{
            "title": "Bendix 5004050X AD-9 Purge Valve Kit - FinditParts",
            "url": "https://www.finditparts.com/products/bendix-5004050x",
            "snippet": "OEM Bendix 5004050X purge valve kit with heater for AD-9 air dryers. Replaces 800405, 109686.",
            "source": "finditparts.com",
            "attributes": {"Voltage": "12V"},
        }], "serper")
        fake_imgs = ([
            {"image_url": "https://cdn.finditparts.com/5004050x-1.jpg", "thumbnail_url": "https://cdn.finditparts.com/5004050x-1.jpg", "source_url": "https://www.finditparts.com/products/bendix-5004050x", "title": "Bendix 5004050X Front", "source": "FinditParts"},
            {"image_url": "https://cdn.fleetpride.com/5004050x-2.jpg", "thumbnail_url": "https://cdn.fleetpride.com/5004050x-2.jpg", "source_url": "https://www.fleetpride.com/parts/5004050x", "title": "Bendix 5004050X Kit", "source": "FleetPride"},
            {"image_url": "https://cdn.bendix.com/5004050x-3.jpg", "thumbnail_url": "https://cdn.bendix.com/5004050x-3.jpg", "source_url": "https://www.bendix.com/5004050x", "title": "Bendix Diagram", "source": "Bendix"},
        ], "serper")
        fake_ai_json = json.dumps({
            "part_number": "5004050X",
            "name": "Bendix AD-9 Purge Valve Kit",
            "manufacturer": "Bendix",
            "category": "air",
            "location": "Bottom of AD-9 air dryer housing",
            "oem_numbers": ["800405", "109686"],
            "compatibility": "Heavy-duty Class 8 trucks equipped with Bendix AD-9 air dryers",
            "summary": "Replacement hard-seat purge valve assembly for Bendix AD-9 air dryers.",
            "how_it_works": "Opens during compressor unload to expel moisture and contaminants from the desiccant cartridge.",
            "symptoms": ["Continuous air leak at purge port", "Moisture in air tanks", "Slow pressure build"],
            "checks": ["Drain system air pressure completely before service", "Inspect purge port for oil/carbon fouling"],
            "recommended_action": "Replace purge valve kit and check air compressor for oil carryover.",
            "specs": [{"label": "Application", "value": "Bendix AD-9"}, {"label": "Voltage", "value": "12V"}],
            "keywords": "bendix ad9 purge valve air dryer 5004050x",
        })

        with patch("backend.ai.parts_ai_lookup.search_part_web", return_value=fake_web), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=fake_imgs), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", "acct"), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", "tok"), \
             patch.object(api_server, "_cf_ai", return_value=fake_ai_json):
            res = self.client.post("/api/parts-manual/ai-enrich", json={"part_number": "5004050X"})
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["ai_used"])
            self.assertEqual(body["photo_count"], 3)
            self.assertEqual(body["draft"]["name"], "Bendix AD-9 Purge Valve Kit")
            self.assertIn("800405", body["draft"]["oem_numbers"])
            self.assertEqual(len(body["draft"]["photos"]), 3)

    def test_user_link_parsing_ssrf_guard_and_equipment_context(self):
        from backend.ai import parts_ai_lookup as pal
        # SSRF guard blocks loopback and metadata IPs
        self.assertFalse(pal._safe_public_url("http://127.0.0.1/admin"))
        self.assertFalse(pal._safe_public_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(pal._safe_public_url("file:///etc/passwd"))

        # HTML + JSON-LD Product page parser extracts specs, OEMs, and product photos
        sample_html = """<!doctype html><html><head>
        <title>Detroit DD15 Oil Pressure Sensor A4721530928 - FinditParts</title>
        <meta property="og:site_name" content="FinditParts">
        <meta property="og:image" content="https://cdn.finditparts.com/og-sensor.jpg">
        <script type="application/ld+json">{
          "@context": "https://schema.org",
          "@type": "Product",
          "name": "Detroit Diesel Oil Pressure Sensor A4721530928",
          "brand": {"@type": "Brand", "name": "Detroit Diesel"},
          "mpn": "A4721530928",
          "sku": "DDE-A4721530928",
          "description": "OEM oil pressure sensor for Detroit DD13, DD15, and DD16 heavy duty diesel engines.",
          "offers": {"@type": "Offer", "priceCurrency": "USD", "price": "148.99"},
          "image": ["https://cdn.finditparts.com/sensor-main.jpg", "https://cdn.finditparts.com/sensor-pin.jpg"],
          "additionalProperty": [{"name": "Thread Size", "value": "M18 x 1.5"}, {"name": "Connector", "value": "3-Pin"}]
        }</script></head><body><h1>Detroit Oil Pressure Sensor</h1><p>Fits Freightliner Cascadia DD15.</p></body></html>"""

        class _FakeResp:
            def __init__(self, payload: bytes):
                self._payload = payload
                self.headers = {"Content-Type": "text/html; charset=utf-8"}
            def read(self, n=-1):
                return self._payload[:n] if n > 0 else self._payload
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        class _FakeOpener:
            def open(self, req, timeout=5.0):
                return _FakeResp(sample_html.encode("utf-8"))

        self._login("101", "super_admin", "Manager Dan")
        with patch.object(pal, "_safe_public_url", return_value=True), \
             patch("backend.ai.parts_visual_search._download", return_value=(sample_html.encode("utf-8"),"https://www.finditparts.com/products/a4721530928","text/html")), \
             patch("backend.ai.parts_ai_lookup.search_part_web", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            res = self.client.post("/api/parts-manual/ai-enrich", json={
                "part_number": "A4721530928",
                "equipment_type": "truck",
                "related_context": "2021 Freightliner Cascadia DD15 · Unit 1204 · Oil pressure sensor fault",
                "source_urls": "https://www.finditparts.com/products/a4721530928",
            })
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(body["links_submitted"], 1)
            self.assertEqual(body["links_parsed"], 1)
            draft = body["draft"]
            self.assertEqual(draft["equipment_type"], "truck")
            self.assertIn("Unit 1204", draft["related_context"])
            self.assertEqual(draft["estimated_price"], "$148.99")
            self.assertIn("DDE-A4721530928", draft["oem_numbers"])
            self.assertGreaterEqual(len(draft["photos"]), 2)
            self.assertEqual(draft["sources"][0]["origin"], "user")
            self.assertEqual(draft["sources"][0]["url"], "https://www.finditparts.com/products/a4721530928")

            # Save and verify search matches by related_context (unit number) and persists estimated_price
            saved = self.client.post("/api/parts-manual", json=draft)
            self.assertEqual(saved.status_code, 201)
            found = self.client.get("/api/parts-manual?q=1204").get_json()["items"]
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["part_number"], "A4721530928")
            self.assertEqual(found[0]["estimated_price"], "$148.99")

    def test_price_ignores_ebay_and_uses_commercial_distributor(self):
        fake_web = [
            {
                "title": "Bendix K041771BXW Slack Adjuster - eBay",
                "url": "https://www.ebay.com/itm/999888777",
                "snippet": "Buy now $126.49 free shipping on eBay.",
                "source": "ebay.com",
                "price": 126.49,
            },
            {
                "title": "Bendix K041771BXW Automatic Slack Adjuster - FinditParts",
                "url": "https://www.finditparts.com/products/k041771bxw",
                "snippet": "Bendix K041771BXW Automatic Slack Adjuster in stock for $85.94.",
                "source": "finditparts.com",
                "price": 85.94,
            },
        ]
        self._login("101", "super_admin", "Manager Dan")
        with patch("backend.ai.parts_ai_lookup.search_part_web", return_value=(fake_web, "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            res = self.client.post("/api/parts-manual/ai-enrich", json={"part_number": "K041771BXW"})
            self.assertEqual(res.status_code, 200)
            draft = res.get_json()["draft"]
            self.assertEqual(draft["estimated_price"], "$85.94")
            self.assertEqual(len(draft["price_quotes"]), 1)
            self.assertEqual(draft["price_quotes"][0]["shop"], "FinditParts")
            self.assertEqual(draft["price_quotes"][0]["price"], "$85.94")

    def test_multi_shop_price_quotes_sorted_and_persisted(self):
        fake_web = [
            {
                "title": "Bendix K041771BXW - eBay",
                "url": "https://www.ebay.com/itm/123456",
                "snippet": "eBay listing $126.49",
                "source": "ebay.com",
                "price": 126.49,
            },
            {
                "title": "Bendix K041771BXW - FleetPride",
                "url": "https://www.fleetpride.com/parts/bendix-k041771bxw",
                "snippet": "In stock at FleetPride for $94.50",
                "source": "fleetpride.com",
                "price": 94.50,
            },
            {
                "title": "Bendix K041771BXW - FinditParts",
                "url": "https://www.finditparts.com/products/k041771bxw",
                "snippet": "FinditParts price $85.94",
                "source": "finditparts.com",
                "price": 85.94,
            },
            {
                "title": "Bendix K041771BXW - TruckPro",
                "url": "https://www.truckpro.com/product/k041771bxw",
                "snippet": "Commercial shop price $89.25",
                "source": "truckpro.com",
                "price": 89.25,
            },
        ]
        self._login("101", "super_admin", "Manager Dan")
        with patch("backend.ai.parts_ai_lookup.search_part_web", return_value=(fake_web, "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            res = self.client.post("/api/parts-manual/ai-enrich", json={"part_number": "K041771BXW"})
            self.assertEqual(res.status_code, 200)
            draft = res.get_json()["draft"]
            self.assertEqual(draft["estimated_price"], "$85.94 – $94.50")
            quotes = draft["price_quotes"]
            self.assertEqual([q["shop"] for q in quotes], ["FinditParts", "TruckPro", "FleetPride"])
            self.assertEqual([q["price"] for q in quotes], ["$85.94", "$89.25", "$94.50"])

            saved = self.client.post("/api/parts-manual", json=draft)
            self.assertEqual(saved.status_code, 201)
            item = saved.get_json()["item"]
            self.assertEqual(len(item["price_quotes"]), 3)
            self.assertEqual(item["price_quotes"][0]["shop"], "FinditParts")
            self.assertEqual(item["price_quotes"][2]["shop"], "FleetPride")

    def test_sak043197_rejects_fake_22_accessory_installment_and_uses_real_shopping_prices(self):
        fake_web = [
            {
                "title": "Automatic Slack Adjuster Clevis Pin Kit for SAK043197 - FinditParts",
                "url": "https://www.finditparts.com/products/clevis-pin-kit-sak043197",
                "snippet": "Clevis pin kit fits SAK043197 only $22.00.",
                "source": "finditparts.com",
                "price": 22.00,
            },
            {
                "title": "TRP SAK043197 Automatic Slack Adjuster - FleetPride",
                "url": "https://www.fleetpride.com/parts/trp-sak043197",
                "snippet": "Pay in 4 interest-free installments of $22.00 or shipping $22. Call for price.",
                "source": "fleetpride.com",
            },
            {
                "title": "Search results for SAK043197 - TruckPro",
                "url": "https://www.truckpro.com/search?q=SAK043197",
                "snippet": "Starting at $22.00 for brake hardware.",
                "source": "truckpro.com",
            },
            {
                "title": "Random Forum Post on Slack Adjusters",
                "url": "https://www.truckerforum.example/thread/sak043197",
                "snippet": "Got mine for $22 at a yard.",
                "source": "truckerforum.example",
            },
            {
                "title": "Different Part SAK043198 - FinditParts",
                "url": "https://www.finditparts.com/products/sak043198",
                "snippet": "SAK043198 slack adjuster $22.50.",
                "source": "finditparts.com",
                "price": 22.50,
            },
        ]
        fake_shopping_resp = {
            "shopping": [
                {
                    "title": "TRP SAK043197 Automatic Slack Adjuster with Straight Clevis",
                    "source": "Ohio Peterbilt",
                    "link": "https://www.ohiopeterbilt.com/products/trp-sak043197",
                    "price": "$63.33",
                },
                {
                    "title": "TRP SAK043197 Automatic Slack Adjuster 28 Spline 5.5 in",
                    "source": "FleetPride",
                    "link": "https://www.fleetpride.com/parts/trp-sak043197",
                    "price": "$67.95",
                },
                {
                    "title": "SAK043197 Clevis Kit",
                    "source": "PartsHawk",
                    "link": "https://www.partshawk.com/sak043197-clevis-kit",
                    "price": "$22.00",
                },
                {
                    "title": "TRP SAK043197 Automatic Slack Adjuster",
                    "source": "eBay",
                    "link": "https://www.google.com/shopping/product/999",
                    "price": "$99.99",
                },
            ]
        }
        self._login("101", "super_admin", "Manager Dan")
        with patch.dict("os.environ", {"SERPER_API_KEY": "test-key"}), \
             patch("backend.ai.parts_ai_lookup.search_part_web", return_value=(fake_web, "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup._serper_post", return_value=fake_shopping_resp), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            res = self.client.post("/api/parts-manual/ai-enrich", json={
                "part_number": "SAK043197",
                "name": "TRP Automatic Slack Adjuster",
            })
            self.assertEqual(res.status_code, 200)
            draft = res.get_json()["draft"]
            self.assertEqual(draft["estimated_price"], "$63.33 – $67.95")
            quotes = draft["price_quotes"]
            self.assertEqual([q["shop"] for q in quotes], ["Ohio Peterbilt", "FleetPride"])
            self.assertEqual([q["price"] for q in quotes], ["$63.33", "$67.95"])

    def test_similar_cases_matches_replaced_part_number_and_oem(self):
        self._login("101", "super_admin", "Manager Dan")
        created = self.client.post("/api/parts-manual", json={
            "part_number": "2180879PE",
            "name": "Paccar Engine Coolant Thermostat",
            "manufacturer": "Paccar",
            "category": "engine",
            "oem_numbers": ["2124041PE"],
        })
        self.assertEqual(created.status_code, 201)
        pid = created.get_json()["item"]["id"]

        fake_cases = [
            {
                "id": "case-thermostat-1",
                "unit_number": "1204",
                "vehicle_type": "truck",
                "driver_name": "Alex M",
                "group_name": "Fleet A",
                "status": "closed",
                "opened_at": "2026-11-20T14:00:00Z",
                "issue_text": "Engine overheating on I-80",
                "part_number": "2180879PE",
                "resolution": "Replaced engine coolant thermostat",
                "shop_info": "TA Truck Service",
                "amount": "$420",
            },
            {
                "id": "case-thermostat-oem",
                "unit_number": "1409",
                "vehicle_type": "truck",
                "driver_name": "Dan R",
                "group_name": "Fleet B",
                "status": "closed",
                "opened_at": "2026-11-18T10:00:00Z",
                "issue_text": "Coolant temp high",
                "replaced_part_numbers": "2124041PE",
            },
            {
                "id": "case-unrelated",
                "unit_number": "1550",
                "vehicle_type": "trailer",
                "driver_name": "Sam K",
                "group_name": "Fleet A",
                "status": "closed",
                "opened_at": "2026-11-25T10:00:00Z",
                "issue_text": "Flat tire on rear axle",
                "part_number": "9999999XX",
            },
        ]
        with patch.object(api_server, "load_cases", return_value=fake_cases):
            res = self.client.get(f"/api/parts-manual/{pid}/similar-cases")
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(body["total"], 2)
            self.assertEqual([c["full_id"] for c in body["items"]], ["case-thermostat-1", "case-thermostat-oem"])
            self.assertEqual(body["items"][0]["matched_codes"], ["2180879PE"])
            self.assertEqual(body["items"][0]["match_source"], "replaced_part")
            self.assertEqual(body["items"][1]["matched_codes"], ["2124041PE"])

    def test_refresh_ai_preserves_existing_photos_price_and_curated_fields(self):
        self._login("101", "super_admin", "Manager Dan")
        created = self.client.post("/api/parts-manual", json={
            "part_number": "2180879PE",
            "name": "Paccar Engine Coolant Thermostat",
            "manufacturer": "Paccar",
            "category": "engine",
            "equipment_type": "truck",
            "related_context": "Paccar MX13 engine",
            "estimated_price": "$85.94",
            "price_quotes": [{"shop": "FinditParts", "price": "$85.94", "price_num": 85.94, "url": "https://www.finditparts.com/p/1", "source": "finditparts.com", "origin": "distributor"}],
            "photos": [{"image_url": "https://cdn.example.com/orig-1.jpg", "thumbnail_url": "https://cdn.example.com/orig-1.jpg", "source_url": "https://www.finditparts.com/p/1", "title": "Paccar 2180879PE Original Photo", "source": "FinditParts"}],
            "oem_numbers": ["2124041PE"],
            "summary": "Detailed verified Paccar thermostat overview.",
        })
        self.assertEqual(created.status_code, 201)
        pid = created.get_json()["item"]["id"]

        # Simulate an AI refresh returning different name/category, different photo, and empty price
        fake_enrich = {
            "draft": {
                "part_number": "2180879PE",
                "name": "Generic Thermostat Valve",
                "manufacturer": "Unknown",
                "category": "other",
                "equipment_type": "",
                "related_context": "",
                "estimated_price": "",
                "price_quotes": [],
                "photos": [{"image_url": "https://cdn.example.com/new-2.jpg", "thumbnail_url": "https://cdn.example.com/new-2.jpg", "source_url": "https://www.fleetpride.com/p/2", "title": "Paccar 2180879PE Extra Photo", "source": "FleetPride"}],
                "oem_numbers": ["2124041PE", "1876543PE"],
                "summary": "Short.",
                "how_it_works": "Opens at 85C to allow coolant flow through the radiator.",
                "symptoms": ["Overheating"],
                "checks": ["Inspect thermostat housing"],
                "sources": [],
            },
            "ai_used": True,
            "photo_count": 1,
            "web_hits": 2,
            "links_parsed": 0,
        }
        with patch("backend.ai.parts_ai_lookup.search_part_web",return_value=([],"test")), patch("backend.ai.parts_ai_lookup.search_part_images",return_value=(fake_enrich["draft"]["photos"],"test")):
            res = self.client.post(f"/api/parts-manual/{pid}/refresh-ai")
            self.assertEqual(res.status_code, 200)
            item = res.get_json()["item"]
            # Curated identity, original primary photo, and saved price MUST be preserved
            self.assertEqual(item["name"], "Paccar Engine Coolant Thermostat")
            self.assertEqual(item["manufacturer"], "Paccar")
            self.assertEqual(item["category"], "engine")
            self.assertEqual(item["estimated_price"], "$85.94")
            self.assertEqual(len(item["price_quotes"]), 1)
            self.assertEqual(item["photos"][0]["image_url"], "https://cdn.example.com/orig-1.jpg")
            self.assertEqual(item["photos"][1]["image_url"], "https://cdn.example.com/new-2.jpg")
            # Routine refresh does not change technical data.
            self.assertNotIn("1876543PE", item["oem_numbers"])
            self.assertEqual(item["how_it_works"], "")
            self.assertEqual(item["summary"], "Detailed verified Paccar thermostat overview.")

    def test_import_sources_and_duplicate_free_import(self):
        self._login("101", "super_admin", "Manager Dan")
        # Seed one existing part so it must be detected as a duplicate
        self.client.post("/api/parts-manual", json={
            "part_number": "2180879PE",
            "name": "Paccar Engine Coolant Thermostat",
            "category": "engine",
        })
        fake_cases = [
            {"id": "c1", "unit_number": "1204", "vehicle_type": "truck", "part_number": "2180879PE", "issue_text": "Overheat"},
            {"id": "c2", "unit_number": "1205", "vehicle_type": "truck", "part_number": "SAK043197", "issue_text": "Slack adjuster"},
            {"id": "c3", "unit_number": "1206", "vehicle_type": "truck", "replaced_part_numbers": "SAK043197, K041771BXW", "issue_text": "Brake check"},
        ]
        with patch.object(api_server, "load_cases", return_value=fake_cases):
            src_res = self.client.get("/api/parts-manual/import-sources")
            self.assertEqual(src_res.status_code, 200)
            sources = src_res.get_json()["sources"]
            case_src = next((s for s in sources if s["id"] == "cases:replaced_parts"), None)
            self.assertIsNotNone(case_src)
            self.assertEqual(case_src["total_unique"], 3)
            self.assertEqual(case_src["duplicate_count"], 1)
            self.assertEqual(case_src["new_count"], 2)

        # Importing an existing part number skips as duplicate without creating a second entry
        dup_res = self.client.post("/api/parts-manual/import-item", json={"part_number": "2180879PE"})
        self.assertEqual(dup_res.status_code, 200)
        self.assertEqual(dup_res.get_json()["status"], "duplicate")

        # Importing a new part enriches and creates it once; second attempt skips as duplicate
        with patch("backend.ai.parts_ai_lookup.search_part_web", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_shopping", return_value=([], "serper_shopping")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            imp1 = self.client.post("/api/parts-manual/import-item", json={"part_number": "SAK043197", "equipment_type": "truck"})
            self.assertEqual(imp1.status_code, 201)
            self.assertEqual(imp1.get_json()["status"], "imported")
            imp2 = self.client.post("/api/parts-manual/import-item", json={"part_number": "SA-K043197"})
            self.assertEqual(imp2.status_code, 200)
            self.assertEqual(imp2.get_json()["status"], "duplicate")

        all_items = self.client.get("/api/parts-manual").get_json()["items"]
        self.assertEqual(len(all_items), 2)

    def test_concurrent_import_lock_blocks_second_user_until_released(self):
        # User A acquires import lock
        self._login("101", "super_admin", "Manager Dan")
        lk1 = self.client.post("/api/parts-manual/import-lock", json={"source_name": "Parts History", "total": 12})
        self.assertEqual(lk1.status_code, 200)
        token_a = lk1.get_json()["lock_token"]
        self.assertTrue(token_a)

        # User B is blocked from acquiring lock, scanning sources, or importing items
        self._login("202", "agent", "Agent Alex")
        lk2 = self.client.post("/api/parts-manual/import-lock", json={"source_name": "Parts History", "total": 12})
        self.assertEqual(lk2.status_code, 409)
        body2 = lk2.get_json()
        self.assertEqual(body2["code"], "import_in_progress")
        self.assertEqual(body2["active_import"]["actor_name"], "Manager Dan")
        self.assertNotIn("lock_token", body2["active_import"])

        src_b = self.client.get("/api/parts-manual/import-sources").get_json()
        self.assertIsNotNone(src_b["active_import"])
        self.assertEqual(src_b["sources"], [])

        imp_b = self.client.post("/api/parts-manual/import-item", json={"part_number": "SAK043197"})
        self.assertEqual(imp_b.status_code, 409)
        self.assertEqual(imp_b.get_json()["code"], "import_in_progress")

        # User B cannot unlock User A's lock
        unlk_b = self.client.post("/api/parts-manual/import-unlock", json={"lock_token": "wrong-token"})
        self.assertFalse(unlk_b.get_json()["released"])

        # User A releases lock -> User B can now acquire it
        self._login("101", "super_admin", "Manager Dan")
        unlk_a = self.client.post("/api/parts-manual/import-unlock", json={"lock_token": token_a})
        self.assertTrue(unlk_a.get_json()["released"])

        self._login("202", "agent", "Agent Alex")
        lk3 = self.client.post("/api/parts-manual/import-lock", json={"source_name": "Parts History", "total": 5})
        self.assertEqual(lk3.status_code, 200)
        self.client.post("/api/parts-manual/import-unlock", json={"lock_token": lk3.get_json()["lock_token"]})

    def test_sb3030cc_combo_clevis_brake_chamber_keeps_real_57_86_price(self):
        fake_shopping_resp = {
            "shopping": [
                {
                    "title": "TRP SB3030CC 30/30 Spring Brake Chamber Combo Clevis",
                    "source": "Peterbilt Parts",
                    "link": "https://www.peterbiltparts.com/products/trp-sb3030cc",
                    "price": "$57.86",
                },
                {
                    "title": "TRP SB3030CC Brake Chamber Assembly",
                    "source": "FleetPride",
                    "link": "https://www.fleetpride.com/parts/trp-sb3030cc",
                    "price": "$81.47",
                },
                {
                    "title": "Clevis Pin Kit for SB3030CC",
                    "source": "PartsHawk",
                    "link": "https://www.partshawk.com/sb3030cc-clevis-pin-kit",
                    "price": "$14.50",
                },
            ]
        }
        self._login("101", "super_admin", "Manager Dan")
        with patch.dict("os.environ", {"SERPER_API_KEY": "test-key"}), \
             patch("backend.ai.parts_ai_lookup.search_part_web", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup._serper_post", return_value=fake_shopping_resp), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            res = self.client.post("/api/parts-manual/ai-enrich", json={"part_number": "SB3030CC"})
            self.assertEqual(res.status_code, 200)
            draft = res.get_json()["draft"]
            self.assertEqual(draft["estimated_price"], "$57.86 – $81.47")
            self.assertEqual([q["shop"] for q in draft["price_quotes"]], ["Peterbilt Parts", "FleetPride"])
            self.assertEqual([q["price"] for q in draft["price_quotes"]], ["$57.86", "$81.47"])

    def test_kit11333_image_search_rejects_trailers_banners_and_keeps_product_photos(self):
        from backend.ai import parts_ai_lookup as pal
        pal._IMAGE_CACHE.clear()
        fake_images_resp = {
            "images": [
                {
                    "title": "53ft Dry Van Semi Trailer For Sale",
                    "imageUrl": "https://cdn.trailerlot.example/semi-trailer.jpg",
                    "thumbnailUrl": "https://cdn.trailerlot.example/semi-trailer-t.jpg",
                    "link": "https://www.trailerlot.example/dry-van-trailer",
                    "source": "TrailerLot",
                    "imageWidth": 800,
                    "imageHeight": 600,
                },
                {
                    "title": "Store Banner Header",
                    "imageUrl": "https://cdn.finditparts.com/wide-banner.jpg",
                    "link": "https://www.finditparts.com/products/kit11333",
                    "source": "FinditParts",
                    "imageWidth": 1200,
                    "imageHeight": 240,
                },
                {
                    "title": "Meritor KIT11333 Genuine Suspension Height Control Valve Kit",
                    "imageUrl": "https://cdn.finditparts.com/products/meritor-kit11333.jpg",
                    "thumbnailUrl": "https://cdn.finditparts.com/products/meritor-kit11333-t.jpg",
                    "link": "https://www.finditparts.com/products/meritor-kit11333",
                    "source": "FinditParts",
                    "imageWidth": 640,
                    "imageHeight": 640,
                },
                {
                    "title": "Meritor Height Control Valve Assembly",
                    "imageUrl": "https://cdn.mytruckshop.example/meritor-valve.jpg",
                    "thumbnailUrl": "https://cdn.mytruckshop.example/meritor-valve-t.jpg",
                    "link": "https://www.mytruckshop.example/product/valve-11333",
                    "source": "MyTruckShop",
                    "imageWidth": 500,
                    "imageHeight": 500,
                },
                {
                    "title": "No Image Placeholder",
                    "imageUrl": "https://cdn.fleetpride.com/assets/no-image-placeholder.png",
                    "link": "https://www.fleetpride.com/parts/kit11333",
                    "source": "FleetPride",
                    "imageWidth": 400,
                    "imageHeight": 400,
                },
            ]
        }
        with patch.dict("os.environ", {"SERPER_API_KEY": "test-key"}), \
             patch("backend.ai.parts_ai_lookup._serper_post", return_value=fake_images_resp):
            photos, provider = pal.search_part_images(
                part_number="KIT11333",
                name="Meritor Genuine Suspension Height Control Valve Kit",
                manufacturer="Meritor",
                category="trailer",
                limit=8,
            )
            self.assertEqual(provider, "serper")
            self.assertEqual(len(photos), 1)
            # Only the full part-number match is retained; related products are rejected.
            self.assertEqual(photos[0]["image_url"], "https://cdn.finditparts.com/products/meritor-kit11333.jpg")

    def test_enrich_scrapes_product_photos_from_top_web_pages(self):
        fake_web = [
            {
                "title": "Meritor KIT11333 Height Control Valve Kit - Big Rig World",
                "url": "https://www.bigrigworld.com/meritor-kit11333",
                "snippet": "Genuine Meritor KIT11333 suspension height control valve kit.",
                "source": "bigrigworld.com",
            }
        ]
        scraped_page = {
            "url": "https://www.bigrigworld.com/meritor-kit11333",
            "source": "Big Rig World",
            "title": "Meritor KIT11333 Height Control Valve Kit",
            "snippet": "Genuine Meritor height control valve kit",
            "parsed": True,
            "attributes": {},
            "photos": [
                {
                    "image_url": "https://cdn.bigrigworld.com/kit11333-main.jpg",
                    "thumbnail_url": "https://cdn.bigrigworld.com/kit11333-main.jpg",
                    "source_url": "https://www.bigrigworld.com/meritor-kit11333",
                    "title": "Meritor KIT11333 Height Control Valve Kit",
                    "source": "Big Rig World",
                }
            ],
            "oem_numbers": ["KIT11333"],
            "prices": [89.50],
            "prices_verified": True,
            "origin": "user",
        }
        self._login("101", "super_admin", "Manager Dan")
        with patch("backend.ai.parts_ai_lookup.search_part_web", return_value=(fake_web, "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_shopping", return_value=([], "serper_shopping")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup.parse_reference_url", return_value=scraped_page), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            res = self.client.post("/api/parts-manual/ai-enrich", json={"part_number": "KIT11333"})
            self.assertEqual(res.status_code, 200)
            draft = res.get_json()["draft"]
            self.assertEqual(len(draft["photos"]), 1)
            self.assertEqual(draft["photos"][0]["image_url"], "https://cdn.bigrigworld.com/kit11333-main.jpg")
            self.assertEqual(draft["estimated_price"], "$89.50")

    def test_edit_and_refresh_keep_catalog_position_stable(self):
        self._login("101", "super_admin", "Manager Dan")
        p1 = self.client.post("/api/parts-manual", json={"part_number": "FIRST-100", "name": "First Part", "category": "air"}).get_json()["item"]
        p2 = self.client.post("/api/parts-manual", json={"part_number": "SECOND-200", "name": "Second Part", "category": "air"}).get_json()["item"]
        p3 = self.client.post("/api/parts-manual", json={"part_number": "THIRD-300", "name": "Third Part", "category": "air"}).get_json()["item"]

        before = [x["id"] for x in self.client.get("/api/parts-manual").get_json()["items"]]
        self.assertEqual(before, [p3["id"], p2["id"], p1["id"]])

        # Edit the oldest part -> position in catalog MUST remain identical
        self.client.put(f"/api/parts-manual/{p1['id']}", json={"location": "Rear axle"})
        after_edit = [x["id"] for x in self.client.get("/api/parts-manual").get_json()["items"]]
        self.assertEqual(after_edit, before)

        # AI Refresh on the oldest part -> position MUST still remain identical
        with patch("backend.ai.parts_ai_lookup.search_part_web", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_shopping", return_value=([], "serper_shopping")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            self.client.post(f"/api/parts-manual/{p1['id']}/refresh-ai")
        after_refresh = [x["id"] for x in self.client.get("/api/parts-manual").get_json()["items"]]
        self.assertEqual(after_refresh, before)

    def test_commercial_truck_shop_outside_hardcoded_list_provides_verified_price(self):
        fake_web = [
            {
                "title": "Paccar 2180879PE Coolant Thermostat - Truck Supply Parts",
                "url": "https://www.trucksupplyparts.com/products/2180879pe",
                "snippet": "OEM Paccar 2180879PE Engine Coolant Thermostat 85C — $74.25 in stock.",
                "source": "trucksupplyparts.com",
            },
            {
                "title": "2180879PE - eBay",
                "url": "https://www.ebay.com/itm/555444",
                "snippet": "$139.99 on eBay",
                "source": "ebay.com",
                "price": 139.99,
            },
        ]
        self._login("101", "super_admin", "Manager Dan")
        with patch("backend.ai.parts_ai_lookup.search_part_web", return_value=(fake_web, "serper")), \
             patch("backend.ai.parts_ai_lookup.search_part_shopping", return_value=([], "serper_shopping")), \
             patch("backend.ai.parts_ai_lookup.search_part_images", return_value=([], "serper")), \
             patch("backend.ai.parts_ai_lookup.parse_reference_url", return_value=None), \
             patch.object(api_server, "CLOUDFLARE_ACCOUNT_ID", ""), \
             patch.object(api_server, "CLOUDFLARE_API_TOKEN", ""):
            res = self.client.post("/api/parts-manual/ai-enrich", json={"part_number": "2180879PE"})
            self.assertEqual(res.status_code, 200)
            draft = res.get_json()["draft"]
            self.assertEqual(draft["estimated_price"], "$74.25")
            self.assertEqual(len(draft["price_quotes"]), 1)
            self.assertEqual(draft["price_quotes"][0]["source"], "trucksupplyparts.com")


    def test_visual_reference_rejects_unrelated_products_and_legacy_photos(self):
        from backend.ai import parts_ai_lookup as pal
        pn = "40010140"
        name = 'Haldex 5" / 6" Arm 28 Spline Automatic Slack Adjuster'
        good = {"image_url": "https://cdn.example.com/40010140-front.jpg", "source_url": "https://www.finditparts.com/products/40010140", "title": "Haldex 40010140 Slack Adjuster", "source": "FinditParts"}
        dog = {"image_url": "https://pets.example.com/purina.jpg", "source_url": "https://pets.example.com/40010140", "title": "Purina ONE Chicken Rice Dry Dog Food", "source": "Pets Warehouse"}
        generic = {"image_url": "https://cdn.example.com/other.jpg", "source_url": "https://www.finditparts.com/products/40010140", "title": "Haldex Automatic Slack Adjuster", "source": "FinditParts"}
        wrong = {**good, "image_url": "https://cdn.example.com/40010140.jpg", "title": "Haldex 40010140 Air Spring"}
        adjacent = {**good, "image_url": "https://cdn.example.com/400101400.jpg", "title": "Haldex 400101400 Slack Adjuster"}
        self.assertEqual(pal.filter_product_photos([dog, generic, wrong, adjacent, good], pn, name, "Haldex"), [good])
        self._login("101", "super_admin", "Manager Dan")
        created = self.client.post("/api/parts-manual", json={"part_number": pn, "name": name, "manufacturer": "Haldex", "photos": [dog, good]}).get_json()["item"]
        self.assertEqual(len(created["photos"]), 1)
        # Simulate historical stored data created before the strict validation.
        with kurtex_db.write_tx() as db:
            db.execute("UPDATE parts_manual_items SET photos_json=? WHERE id=?", (json.dumps([dog, generic, good]), created["id"]))
        item = pm_store.get_part(created["id"])
        self.assertEqual([p["image_url"] for p in item["photos"]], [good["image_url"]])
        fake = {"draft": {"photos": [dog, generic]}, "ai_used": False, "photo_count": 2, "web_hits": 0, "links_parsed": 0}
        with patch.object(pal,"search_part_web",return_value=([],"test")),patch.object(pal,"search_part_images",return_value=(fake["draft"]["photos"],"test")):
            res = self.client.post("/api/parts-manual/"+created["id"]+"/refresh-ai")
            self.assertEqual(res.status_code, 200)
            self.assertEqual([p["image_url"] for p in res.get_json()["item"]["photos"]], [good["image_url"]])

    def test_visual_reference_accepts_normalized_codes_not_substrings(self):
        from backend.ai import parts_ai_lookup as pal
        self.assertTrue(pal._photo_code_match("W01-358-9781", "Firestone W013589781"))
        self.assertTrue(pal._photo_code_match("4324711000", "WABCO 432 471 100 0"))
        self.assertFalse(pal._photo_code_match("40010140", "400101400"))
        self.assertFalse(pal._photo_code_match("40010140", "X40010140"))


    def test_v2_gallery_registry_hides_legacy_and_untrusted_client_photos(self):
        from backend.storage import parts_visual_store as visual
        self._login()
        p={"part_number":"40010140","name":"Haldex Automatic Slack Adjuster","manufacturer":"Haldex",
           "photos":[{"image_url":"https://cdn.example.com/wrong.jpg","title":"Haldex 40010140 Slack Adjuster","source_url":"https://finditparts.com/products/40010140"}]}
        good={"image_url":"https://cdn.example.com/good.jpg","title":"Haldex 40010140 Slack Adjuster","source_url":"https://finditparts.com/products/40010140","source":"FinditParts"}
        with patch.dict(os.environ,{"PARTS_VISUAL_V2":"1"}):
            result=self.client.post("/api/parts-manual",json=p)
            self.assertEqual(result.status_code,201)
            item=result.get_json()["item"]
            self.assertEqual(item["photos"],[])
            self.assertTrue(pm_store.get_part(item["id"])["photos"])
            visual.save_gallery(p["part_number"],p["name"],p["manufacturer"],[good])
            listing=self.client.get("/api/parts-manual").get_json()["items"]
            self.assertEqual(listing[0]["photos"][0]["image_url"],good["image_url"])
            detail=self.client.get("/api/parts-manual/"+item["id"]).get_json()["item"]
            self.assertEqual(detail["photos"][0]["image_url"],good["image_url"])
            updated=self.client.put("/api/parts-manual/"+item["id"],json={"location":"Rear axle"}).get_json()["item"]
            self.assertEqual(updated["photos"][0]["image_url"],good["image_url"])
            visual.invalidate_gallery(p["part_number"],p["name"],p["manufacturer"])
            self.assertEqual(self.client.get("/api/parts-manual/"+item["id"]).get_json()["item"]["photos"],[])

    def test_v2_snapshot_api_requires_auth_and_serves_verified_bytes(self):
        digest="a"*64
        path="/api/parts-manual/visual-assets/"+digest
        self.assertEqual(self.client.get(path).status_code,401)
        self._login()
        with patch("backend.storage.parts_visual_store.read_asset",return_value=b"jpeg") as read:
            response=self.client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.data,b"jpeg")
            self.assertEqual(response.mimetype,"image/jpeg")
            self.assertEqual(response.headers["Cache-Control"],"no-store")
            read.assert_called_once_with(digest)

    def test_developer_maintenance_requires_role_and_confirmation(self):
        self._login("101","manager")
        self.assertEqual(self.client.get("/api/parts-manual/maintenance").status_code,403)
        self.assertEqual(self.client.post("/api/parts-manual/maintenance/refresh/x").status_code,403)
        with patch.object(api_server,"_current_viewer_role",return_value="developer"):
            part=pm_store.create_part({"part_number":"40010140","name":"Slack Adjuster"})
            data=self.client.get("/api/parts-manual/maintenance").get_json()
            self.assertIn(part["id"],data["ids"])
            self.assertEqual(self.client.post("/api/parts-manual/maintenance",json={"action":"delete_all"}).status_code,400)
            self.assertEqual(self.client.post("/api/parts-manual/maintenance",json={"action":"delete_all","confirmation":"DELETE ALL PARTS","expected_count":2}).status_code,409)
            self.assertIsNotNone(pm_store.get_part(part["id"]))
            # Destructive action is tested against the isolated temporary test DB.
            self.assertEqual(self.client.post("/api/parts-manual/maintenance",json={"action":"delete_all","confirmation":"DELETE ALL PARTS","expected_count":1}).get_json()["deleted"],1)

    def test_photo_refresh_never_calls_price_engine_or_changes_prices(self):
        self._login()
        part=pm_store.create_part({"part_number":"40010140","name":"Haldex Slack Adjuster","manufacturer":"Haldex","estimated_price":"$100.00","summary":"Keep exact text","price_quotes":[{"shop":"Old","price":"$100.00","price_num":100,"url":"https://finditparts.com/p/123"}]})
        with patch.dict(os.environ,{"PARTS_VISUAL_V2":"1"}),patch("backend.ai.parts_ai_lookup.search_part_web",return_value=([],"test")),patch("backend.ai.parts_visual_search.search",return_value=[]) as photos,patch("backend.ai.parts_visual_search.exact_supplier_quotes",side_effect=AssertionError("Photo refresh must not fetch price")):
            data=self.client.post("/api/parts-manual/"+part["id"]+"/refresh-ai").get_json()
            self.assertEqual(data["mode"],"photos")
            self.assertEqual(data["item"]["estimated_price"],"$100.00")
            self.assertEqual(data["item"]["price_quotes"],part["price_quotes"])
            self.assertEqual(data["item"]["summary"],"Keep exact text")
            self.assertFalse(data["changed"])
            photos.assert_called_once()

    def test_explicit_price_refresh_preserves_photos(self):
        self._login()
        part=pm_store.create_part({"part_number":"40010140","name":"Haldex Slack Adjuster","manufacturer":"Haldex","estimated_price":"$100.00"})
        with patch("backend.ai.parts_ai_lookup.search_part_web",return_value=([],"test")),patch("backend.ai.parts_visual_search.exact_supplier_quotes",return_value=[]) as prices,patch("backend.ai.parts_visual_search.search",side_effect=AssertionError("Price refresh must not fetch photos")):
            data=self.client.post("/api/parts-manual/"+part["id"]+"/refresh-ai",json={"mode":"prices"}).get_json()
            self.assertEqual(data["item"]["estimated_price"],"$100.00")
            self.assertFalse(data["changed"])
            prices.assert_called_once()

if __name__ == "__main__":
    unittest.main()
