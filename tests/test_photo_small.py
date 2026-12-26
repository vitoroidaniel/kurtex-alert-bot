import io, os, tempfile, time, unittest
from pathlib import Path

from PIL import Image
from backend.storage import photo_small


class PhotoSmallTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "a.jpg"

    def photo(self, size, **k):
        Image.effect_noise(size, 60).convert("RGB").save(self.path, "JPEG", quality=92, **k)

    def test_large_photo_gets_small_and_keeps_its_shape(self):
        self.photo((2400, 1800))
        data = photo_small.small(self.path)
        with Image.open(io.BytesIO(data)) as im:
            self.assertEqual((im.format, im.size), ("WEBP", (480, 360)))
        self.assertLess(len(data), self.path.stat().st_size / 5)

    def test_phone_photo_is_turned_upright(self):
        exif = Image.Exif(); exif[274] = 6
        self.photo((1600, 1200), exif=exif)
        with Image.open(io.BytesIO(photo_small.small(self.path))) as im:
            self.assertEqual(im.size, (360, 480))

    def test_replaced_photo_is_read_again(self):
        self.photo((1200, 900)); first = photo_small.small(self.path)
        self.photo((900, 1200)); os.utime(self.path, (time.time() + 5,) * 2)
        self.assertNotEqual(first, photo_small.small(self.path))

    def test_no_photo_gives_none(self):
        self.path.write_bytes(b"not a photo")
        self.assertIsNone(photo_small.small(self.path))
        self.assertIsNone(photo_small.small(self.path.with_name("missing.jpg")))


if __name__ == "__main__":
    unittest.main()
