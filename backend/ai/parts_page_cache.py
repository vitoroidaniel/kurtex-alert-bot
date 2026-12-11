"""Short-lived process-local product-page cache with bounded concurrent fetches."""
from collections import OrderedDict
from threading import Lock
import hashlib
import time

_LOCK=Lock()
_STRIPES=[Lock() for _ in range(16)]
_CACHE=OrderedDict()
_MAX_ENTRIES=12
_TTL=180


def fetch(url,*,supplier_only=False):
    from backend.ai import parts_visual_search as visual
    # Trusted supplier requests can reuse a page only if all redirects are
    # constrained to the trusted supplier allowlist.
    supplier_only=bool(supplier_only or visual.supplier_host(url))
    key=(url,supplier_only)
    stripe=_STRIPES[int(hashlib.sha256(url.encode()).hexdigest()[:4],16)%len(_STRIPES)]
    with stripe:
        with _LOCK:
            hit=_CACHE.get(key)
            if hit and hit[0]>time.monotonic():
                _CACHE.move_to_end(key)
                return hit[1]
        result=visual._download(url,2_000_000,("text/html","application/xhtml+xml"),supplier_only=supplier_only)
        with _LOCK:
            _CACHE[key]=(time.monotonic()+_TTL,result)
            _CACHE.move_to_end(key)
            while len(_CACHE)>_MAX_ENTRIES:
                _CACHE.popitem(last=False)
        return result
