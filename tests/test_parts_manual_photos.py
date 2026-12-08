import io
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from backend.storage import db, parts_manual_store as parts, parts_manual_photos as manual
from backend.storage import parts_visual_store as registry
from backend.ai import parts_visual_search as visual

class ManualGalleryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.env=patch.dict("os.environ",{"DATA_DIR":self.temp.name,"PARTS_VISUAL_V2":"1"})
        self.env.start()
        db.close_all_connections()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(db.close_all_connections)
        self.part=parts.create_part({"part_number":"SA40010211","name":"Automatic Slack Adjuster","manufacturer":"TRP"})

    def image(self,color):
        buf=io.BytesIO()
        Image.new("RGB",(100,100),color).save(buf,format="PNG")
        return buf.getvalue()

    def test_uploads_survive_refresh_and_reorder(self):
        ident=self.part["id"]
        self.assertTrue(manual.add(ident,"100",raw=self.image("red")))
        self.assertTrue(manual.add(ident,"100",raw=self.image("blue")))
        self.assertFalse(manual.add(ident,"100",raw=self.image("red")))
        photos=registry.present(parts.get_part(ident))["photos"]
        self.assertEqual(len(photos),2)
        self.assertTrue(all(p["verification"]=="manual" for p in photos))
        second=photos[1]["manual_id"]
        manual.change(ident,second,"cover")
        registry.save_gallery("SA40010211","Automatic Slack Adjuster","TRP",[{"title":"TRP SA40010211 Slack Adjuster","image_url":"https://example.com/auto.jpg","source_url":"https://example.com/part"}])
        view=registry.present(parts.get_part(ident))["photos"]
        self.assertEqual(view[0]["manual_id"],second)
        self.assertEqual(len(view),3)
        self.assertTrue(manual.read(second).startswith(b"\xff\xd8"))
        manual.change(ident,second,"delete")
        self.assertIsNone(manual.read(second))
        parts.delete_part(ident)
        self.assertEqual(manual.list_many([ident]),{})

    def test_remote_url_requires_valid_image_and_is_not_copied(self):
        ident=self.part["id"]
        with self.assertRaises(ValueError):
            manual.add(ident,"100",url="http://127.0.0.1/image.jpg")
        with patch.object(visual,"prepare_image",return_value=(b"jpeg","digest",400,400)):
            manual.add(ident,"100",url="https://example.com/part.jpg")
        photo=registry.present(self.part)["photos"][0]
        self.assertEqual(photo["image_url"],"https://example.com/part.jpg")
        self.assertIsNone(manual.read(photo["manual_id"]))
        with self.assertRaises(ValueError):
            manual.add(ident,"100",raw=b"not an image")

    def test_exact_code_with_brake_adjuster_synonym_and_supplier_brand_difference(self):
        p={"title":"SA40010211 Automatic Brake Adjuster","image_url":"https://example.com/photo.jpg","source_url":"https://bigrigworld.com/products/sa40010211","source":"Big Rig World"}
        self.assertTrue(visual.discovery_matches(p,"SA40010211","Automatic Slack Adjuster","TRP"))
        found=visual.verify_candidates("SA40010211","Automatic Slack Adjuster","TRP",[p],loader=lambda *args:(b"image","digest",500,500),cache_get=lambda *args:None,cache_put=lambda *args:None,vision=lambda *args:self.fail("Exact supplier listing should not require AI"),prefer_source=True)
        self.assertEqual(found[0]["verification"],"source_matched")
        self.assertFalse(visual.discovery_matches({**p,"title":"SA40010212 Brake Adjuster","source_url":"https://bigrigworld.com/products/sa40010212"},"SA40010211","Automatic Slack Adjuster","TRP"))
