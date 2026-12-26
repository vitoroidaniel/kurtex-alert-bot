"""Small versions of case photos for the previews in a case window. Kept in memory only, so a deleted photo leaves nothing behind."""
import io
from collections import OrderedDict
from pathlib import Path
from threading import Lock

EDGE = 480
TYPES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_KEEP = 24 * 1024 * 1024
_kept = OrderedDict()
_size = 0
_lock = Lock()


def _shrink(source):
    from PIL import Image, ImageOps
    with Image.open(source) as image:
        if image.width * image.height > 60_000_000:
            return None
        image.draft("RGB", (EDGE * 2, EDGE * 2))  # JPEG: decode only as much as the preview needs
        image = ImageOps.exif_transpose(image)
        image.thumbnail((EDGE, EDGE))
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        out = io.BytesIO()
        image.save(out, "WEBP", quality=76, method=2)
        return out.getvalue()


def small(path):
    """WebP bytes of at most 480 px, or None when the file is not a photo that can be made smaller."""
    global _size
    path = Path(path)
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        with _lock:
            if key in _kept:
                _kept.move_to_end(key)
                return _kept[key]
        data = _shrink(path)
    except Exception:
        return None
    if not data or len(data) >= stat.st_size:
        return None
    with _lock:
        if key not in _kept:
            _kept[key] = data
            _size += len(data)
            while _size > _KEEP:
                _size -= len(_kept.popitem(last=False)[1])
    return data
