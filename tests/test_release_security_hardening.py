import io
import unittest
import zipfile
from unittest.mock import patch,MagicMock
from backend.infrastructure.postgres import validate_url
from backend.core.safe_office_upload import validate_office_archive
from backend.ai import parts_visual_search as visual

class ReleaseSecurityTests(unittest.TestCase):
    def test_private_postgres_uri_overrides(self):
        base="postgresql://user:pass@db.railway.internal/kurtex_live_fixture"
        self.assertEqual(validate_url(base,True),base)
        for suffix in ("?host=127.0.0.1","?hostaddr=127.0.0.1","?dbname=other","?options=-csearch_path%3Dpublic","?service=other","?sslmode=prefer&sslmode=require","#fragment"):
            with self.subTest(suffix=suffix),self.assertRaises(ValueError):validate_url(base+suffix,True)
        with self.assertRaises(ValueError):validate_url("postgresql://user:pass@public.example.com/db",True)
    def archive(self,extras=()):
        raw=io.BytesIO()
        with zipfile.ZipFile(raw,"w",compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml","fixture")
            z.writestr("word/document.xml","fixture")
            for name,data in extras:z.writestr(name,data)
        return raw.getvalue()
    def test_office_archive_bounds(self):
        validate_office_archive(self.archive(),".docx")
        for extras in ([("../escape","fixture")],[("word/vbaProject.bin","fixture")],[("word/large.xml",b"x"*(16*1024*1024+1))]):
            with self.assertRaises(ValueError):validate_office_archive(self.archive(extras),".docx")
        with self.assertRaises(ValueError):validate_office_archive(self.archive(),".xlsx")
    def test_pinned_fetch_redirect_rechecks_address(self):
        response=MagicMock()
        response.status=302
        response.getheader.return_value="https://private.example.test/internal"
        with patch.object(visual,"_public_address",side_effect=["93.184.215.14",ValueError("non-public")]) as resolve,patch.object(visual,"_PinnedHTTPS") as conn:
            conn.return_value.getresponse.return_value=response
            with self.assertRaises(ValueError):visual._download("https://public.example.test/product",1000,("text/html",),include_content_type=True)
            self.assertEqual(resolve.call_count,2)
            self.assertEqual(conn.call_count,1)
            self.assertEqual(conn.call_args.args[:2],("public.example.test","93.184.215.14"))
        with patch.object(visual,"_PinnedHTTPS") as conn:
            with self.assertRaises(ValueError):visual._download("http://public.example.test/product",1000,("text/html",))
            conn.assert_not_called()
