"""Bounded reference-page parsing and product metadata extraction."""
from __future__ import annotations
from html.parser import HTMLParser
from ipaddress import ip_address
import json
import logging
import re
import socket
from urllib.parse import urlparse,urljoin
import urllib.request
from .identity import _is_usable_image_url,_photo_code_match,normalize_part_number
from .pricing import _parse_price_float,_parse_usd_price,_summarize_prices
logger=logging.getLogger(__name__)

def _safe_public_url(url: str) -> bool:
    """Block non-HTTP schemes, embedded creds, custom ports, and private/loopback/link-local IPs."""
    try:
        parsed = urlparse(str(url or "").strip())
        if parsed.scheme not in ("http", "https"):
            return False
        if not parsed.hostname or parsed.username or parsed.password:
            return False
        if parsed.port not in (None, 80, 443):
            return False
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        if not infos:
            return False
        return all(ip_address(row[4][0]).is_global for row in infos)
    except Exception:
        return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, newurl)
        if not _safe_public_url(target):
            return None
        return super().redirect_request(req, fp, code, msg, headers, target)


class _PartPageParser(HTMLParser):
    """Extract title, OpenGraph metadata, JSON-LD Product schema, clean body text, and product images."""

    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.title = ""
        self.meta: dict[str, str] = {}
        self.json_ld_raw: list[str] = []
        self.images: list[tuple[str, str]] = []
        self.text_chunks: list[str] = []
        self.micro_prices: list[str] = []
        self._in_title = False
        self._in_ld = False
        self._in_price_tag = ""
        self._price_buf: list[str] = []
        self._ld_buf: list[str] = []
        self._skip_depth = 0
        self._text_len = 0

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t in ("script", "style", "nav", "footer", "svg", "noscript", "iframe"):
            if t == "script" and "ld+json" in amap.get("type", "").lower():
                self._in_ld = True
                self._ld_buf = []
            else:
                self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        elif t == "meta":
            key = (amap.get("property") or amap.get("name") or amap.get("itemprop") or "").lower()
            content = amap.get("content", "")
            if key in (
                "description", "og:title", "og:description", "og:image", "og:site_name", "og:type",
                "twitter:image", "twitter:title", "product:price:amount", "og:price:amount",
                "product:price:currency", "og:price:currency", "price", "pricecurrency",
                "product:retailer_item_id", "product:mpn", "mpn", "product:brand", "product:availability", "product:condition",
            ) and content:
                self.meta.setdefault(key, content[:600])
        elif self._skip_depth == 0:
            # Capture structured e-commerce microdata / data-price attributes on product elements
            if amap.get("itemprop", "").lower() == "price":
                if amap.get("content"):
                    self.micro_prices.append(amap["content"][:40])
                elif not self._in_price_tag:
                    self._in_price_tag = t
                    self._price_buf = []
            for p_attr in ("data-price-amount", "data-product-price", "data-price"):
                if amap.get(p_attr) and len(self.micro_prices) < 4:
                    self.micro_prices.append(amap[p_attr][:40])
        if t == "img" and self._skip_depth == 0 and len(self.images) < 20:
            raw_src = amap.get("data-zoom-image") or amap.get("data-large-src") or amap.get("data-src") or amap.get("src") or ""
            if raw_src and not raw_src.startswith("data:"):
                abs_url = urljoin(self.base_url, raw_src)
                alt = amap.get("alt") or amap.get("title") or ""
                if _is_usable_image_url(abs_url):
                    low = (abs_url + " " + alt).lower()
                    if not any(x in low for x in ("logo", "icon", "sprite", "avatar", "banner", "badge", "pixel", "placeholder", "spinner")):
                        self.images.append((abs_url, alt[:140]))

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "script" and self._in_ld:
            self._in_ld = False
            blob = "".join(self._ld_buf).strip()
            if blob:
                self.json_ld_raw.append(blob)
            self._ld_buf = []
            return
        if self._in_price_tag and t == self._in_price_tag:
            raw_p = "".join(self._price_buf).strip()
            if raw_p and len(self.micro_prices) < 4:
                self.micro_prices.append(raw_p[:40])
            self._in_price_tag = ""
            self._price_buf = []
        if t in ("script", "style", "nav", "footer", "svg", "noscript", "iframe") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_ld:
            self._ld_buf.append(data)
            return
        if self._in_title:
            self.title += data
            return
        if self._in_price_tag:
            self._price_buf.append(data)
        if self._skip_depth == 0 and self._text_len < 3400:
            clean = re.sub(r"\s+", " ", data).strip()
            if clean:
                self.text_chunks.append(clean)
                self._text_len += len(clean) + 1


def _extract_product_ld(blobs: list[str], base_url: str) -> dict:
    """Pull structured Product details (name, brand, mpn/sku, specs, prices, images) from JSON-LD."""
    out: dict = {"images": [], "specs": {}, "oem_numbers": [], "prices": []}

    def _collect_offers(offers):
        if isinstance(offers, list):
            for o in offers:
                _collect_offers(o)
            return
        if not isinstance(offers, dict):
            return
        curr = str(offers.get("priceCurrency") or "USD").upper()
        if curr and curr not in ("USD", "$", "US$"):
            return
        direct = _parse_price_float(offers.get("price"))
        if direct is not None:
            if direct not in out["prices"]:
                out["prices"].append(round(direct, 2))
        else:
            for k in ("lowPrice", "highPrice"):
                val = _parse_price_float(offers.get(k))
                if val is not None and val not in out["prices"]:
                    out["prices"].append(round(val, 2))
        if "offers" in offers:
            _collect_offers(offers["offers"])

    def walk(node):
        if isinstance(node, list):
            for x in node:
                walk(x)
            return
        if not isinstance(node, dict):
            return
        if "@graph" in node:
            walk(node["@graph"])
        t = node.get("@type")
        types = [t] if isinstance(t, str) else (t if isinstance(t, list) else [])
        if any(str(x).lower().rsplit("/", 1)[-1] == "product" for x in types):
            if out.get("_product_seen"):
                return
            out["_product_seen"] = True
            if node.get("name") and not out.get("name"):
                out["name"] = str(node["name"]).strip()[:160]
            if node.get("description") and not out.get("description"):
                out["description"] = re.sub(r"\s+", " ", str(node["description"])).strip()[:900]
            brand = node.get("brand")
            if isinstance(brand, dict):
                brand = brand.get("name")
            if brand and not out.get("brand"):
                out["brand"] = str(brand).strip()[:80]
            for key in ("mpn", "sku", "productID", "gtin13", "gtin12"):
                v = node.get(key)
                if isinstance(v, (str, int)) and str(v).strip():
                    val = str(v).strip()[:64]
                    if key == "mpn" and not out.get("mpn"):
                        out["mpn"] = val
                    if val not in out["oem_numbers"]:
                        out["oem_numbers"].append(val)
            imgs = node.get("image")
            if isinstance(imgs, str):
                imgs = [imgs]
            elif isinstance(imgs, dict):
                imgs = [imgs.get("url") or imgs.get("contentUrl") or ""]
            if isinstance(imgs, list):
                for im in imgs:
                    u = im.get("url") or im.get("contentUrl") if isinstance(im, dict) else str(im or "")
                    u = urljoin(base_url, u.strip()) if u else ""
                    if _is_usable_image_url(u) and u not in out["images"]:
                        out["images"].append(u)
            for prop in (node.get("additionalProperty") or []):
                if isinstance(prop, dict) and prop.get("name") and prop.get("value") is not None:
                    out["specs"][str(prop["name"]).strip()[:60]] = str(prop["value"]).strip()[:140]
            if node.get("offers"):
                _collect_offers(node.get("offers"))

    for blob in blobs[:6]:
        try:
            walk(json.loads(blob))
        except Exception:
            continue
    return out


def extract_urls(raw) -> list[str]:
    if isinstance(raw, list):
        candidates = [str(x or "").strip() for x in raw]
    else:
        candidates = re.findall(r"https?://[^\s,<>\"']+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        u = c.rstrip(").,;")
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            out.append(u[:1200])
            if len(out) >= 5:
                break
    return out


def parse_reference_url(url: str, timeout: float = 5.0) -> dict | None:
    """Safely fetch and parse a user-submitted part URL for title, specs, text, and product photos."""
    from backend.ai.parts_ai_lookup import _safe_public_url, _extract_product_ld
    if not _safe_public_url(url):
        return None
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(600_001)
    except Exception as exc:
        logger.info("User part URL fetch skipped for %s: %s", url, exc)
        return {
            "url": url,
            "source": host[:80],
            "title": host[:80],
            "snippet": "",
            "parsed": False,
            "attributes": {},
            "photos": [],
            "oem_numbers": [],
            "origin": "user",
        }

    if "pdf" in ctype:
        text = ""
        try:
            import io
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            text = re.sub(r"\s+", " ", "\n".join((p.extract_text() or "") for p in reader.pages[:4])).strip()[:2600]
        except Exception:
            text = ""
        return {
            "url": url,
            "source": host[:80],
            "title": (host + " PDF document")[:160],
            "snippet": text,
            "parsed": bool(text),
            "attributes": {},
            "photos": [],
            "oem_numbers": [],
            "origin": "user",
        }

    if "html" not in ctype and "text/" not in ctype and "xml" not in ctype:
        return None

    html = raw.decode("utf-8", errors="replace")
    parser = _PartPageParser(url)
    try:
        parser.feed(html)
    except Exception:
        pass

    ld = _extract_product_ld(parser.json_ld_raw, url)
    title = (ld.get("name") or parser.meta.get("og:title") or parser.title or host).strip()
    title = re.sub(r"\s+", " ", title)[:180]
    desc = ld.get("description") or parser.meta.get("og:description") or parser.meta.get("description") or ""
    body_text = " ".join(parser.text_chunks)[:2400]
    snippet = (desc + ("\n" + body_text if body_text else "")).strip()[:2600]

    photos: list[dict] = []
    seen_imgs: set[str] = set()

    def add_photo(img_u: str, p_title: str = ""):
        if not _is_usable_image_url(img_u) or img_u in seen_imgs:
            return
        seen_imgs.add(img_u)
        photos.append({
            "image_url": img_u,
            "thumbnail_url": img_u,
            "source_url": url,
            "title": (p_title or title)[:160],
            "source": (parser.meta.get("og:site_name") or host)[:80],
        })

    # Only use images belonging to the primary structured Product. Arbitrary
    # DOM images can be recommendations, ads, accessories or another product.
    product_title = (title + (" " + str(ld["mpn"]) if ld.get("mpn") and not _photo_code_match(ld["mpn"], title) else ""))[:160]
    for im in ld.get("images") or []:
        add_photo(im, product_title)
    if not photos:
        for meta_key in ("og:image", "twitter:image"):
            if parser.meta.get(meta_key):
                add_photo(urljoin(url, parser.meta[meta_key]), title)
    for img_u, alt in parser.images[:20]:
        if ld.get("mpn") and _photo_code_match(ld["mpn"], alt):
            add_photo(img_u, alt)

    attrs = dict(ld.get("specs") or {})
    if ld.get("brand"):
        attrs.setdefault("Brand", ld["brand"])
    if ld.get("mpn"):
        attrs.setdefault("MPN", ld["mpn"])

    # Only trust structured product price metadata (JSON-LD Product.offers or OpenGraph/microdata price tags);
    # never scrape arbitrary $xx numbers from HTML body text (shipping banners, financing, or related accessories).
    prices: list[float] = list(ld.get("prices") or [])
    meta_curr = (
        parser.meta.get("product:price:currency")
        or parser.meta.get("og:price:currency")
        or parser.meta.get("pricecurrency")
        or "USD"
    ).strip().upper()
    if meta_curr in ("", "USD", "$", "US$"):
        for mk in ("product:price:amount", "og:price:amount", "price"):
            pv = _parse_usd_price(parser.meta.get(mk))
            if pv is not None and pv not in prices:
                prices.append(pv)
        if not prices:
            for mp in parser.micro_prices:
                pv = _parse_usd_price(mp)
                if pv is not None and pv not in prices:
                    prices.append(pv)
    est_price = _summarize_prices(prices)
    if est_price:
        attrs.setdefault("Price", est_price)

    return {
        "url": url,
        "source": (parser.meta.get("og:site_name") or host)[:80],
        "title": title,
        "snippet": snippet,
        "parsed": bool(snippet or photos or attrs),
        "attributes": attrs,
        "photos": photos[:6],
        "oem_numbers": ld.get("oem_numbers") or [],
        "prices": prices,
        "prices_verified": bool(prices),
        "origin": "user",
    }
