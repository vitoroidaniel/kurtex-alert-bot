"""Evidence-first image engine. No hardcoded part numbers or mandatory vision gate.

Product-bound images and strongly corroborated supplier results are ranked.
Weak search previews remain review-only; vision cannot establish an exact SKU.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
import time
from threading import BoundedSemaphore
from urllib.parse import urljoin,urlsplit

from backend.ai import parts_providers as providers

log=logging.getLogger(__name__)
VERSION="parts-engine-3.1"
_SLOTS=BoundedSemaphore(2)


def enabled():
    return providers.enabled("PARTS_ENGINE_V3")


def _products(blobs):
    def walk(node):
        if isinstance(node,list):
            for v in node:
                yield from walk(v)
        elif isinstance(node,dict):
            types=node.get("@type",[])
            if isinstance(types,str):
                types=[types]
            if any(str(t).lower().rsplit("/",1)[-1]=="product" for t in types):
                yield node
            if "@graph" in node:
                yield from walk(node["@graph"])
            # A list of products is not a primary product page.
    for blob in blobs[:12]:
        try:
            yield from walk(json.loads(blob))
        except (ValueError,TypeError,RecursionError):
            continue


def _compatible(name,title,manufacturer=""):
    from backend.ai import parts_ai_lookup as old
    from backend.ai.parts_visual_search import spec_conflict
    expected=old.component_families(name)
    actual=old.component_families(title)
    return not ((expected and actual and expected.isdisjoint(actual)) or
                old._is_mismatched_accessory(name,title) or spec_conflict(name,title) or
                old._PHOTO_OFF_TOPIC.search(title))


def extract_product_images(html,url,pn,name,manufacturer=""):
    """Only images explicitly bound to a matching Product node or primary product metadata."""
    from backend.ai import parts_ai_lookup as old
    from backend.ai.parts_visual_search import component_agrees
    if not providers.public_https(url) or old._is_category_or_search_url(url):
        return []
    parser=old._PartPageParser(url)
    parser.feed(html)
    norm=old.normalize_part_number
    code=norm(pn)
    if len(code)<4:
        return []
    products=list(_products(parser.json_ld_raw))
    out=[]
    for product in products:
        title=str(product.get("name") or "").strip()
        mpn=product.get("mpn")
        sku=product.get("sku")
        # An explicit, different MPN always wins over text or seller SKU.
        if mpn and norm(str(mpn))!=code:
            continue
        exact_mpn=bool(mpn and norm(str(mpn))==code)
        exact_sku=bool(sku and norm(str(sku))==code)
        exact_title=old._photo_code_match(pn,title)
        if not title or not (exact_mpn or exact_sku or exact_title):
            continue
        if not _compatible(name,title,manufacturer):
            continue
        brand=product.get("brand")
        brand=brand.get("name","") if isinstance(brand,dict) else str(brand or "")
        if manufacturer and brand and not exact_mpn:
            if not (old._extract_tokens(manufacturer)<=old._extract_tokens(brand) or old._extract_tokens(brand)<=old._extract_tokens(manufacturer)):
                continue
        # Without an explicit MPN, demand component agreement as well.
        if not exact_mpn and not component_agrees(name,title,manufacturer):
            continue
        images=product.get("image") or []
        if not isinstance(images,list):
            images=[images]
        for image in images[:6]:
            if isinstance(image,dict):
                image=image.get("url") or image.get("contentUrl") or ""
            if not isinstance(image,str) or not image:
                continue
            out.append(_candidate(urljoin(url,image),url,pn,title,"mpn" if exact_mpn else "product"))
    # Some catalogs expose only OpenGraph product metadata. Require an exact
    # title and component; do not treat arbitrary page/gallery images as exact.
    if not products and not out:
        title=parser.meta.get("og:title") or parser.title
        page_code=old._photo_code_match(pn,title) or old._photo_code_match(pn,urlsplit(url).path)
        if (parser.meta.get("og:type","").lower()=="product" and
                page_code and component_agrees(name,title,manufacturer) and
                _compatible(name,title,manufacturer) and parser.meta.get("og:image")):
            out.append(_candidate(urljoin(url,parser.meta["og:image"]),url,pn,title,"product_meta"))
        for image,alt in parser.images:
            if (page_code and old._photo_code_match(pn,alt) and
                    component_agrees(name,title,manufacturer) and component_agrees(name,alt,manufacturer) and
                    _compatible(name,alt,manufacturer)):
                out.append(_candidate(image,url,pn,alt,"image_alt"))
    return [p for p in out if p]


def _candidate(image,url,pn,title,evidence):
    from backend.ai import parts_ai_lookup as old
    if not providers.public_https(image) or not old._is_usable_image_url(image):
        return None
    if not old._photo_code_match(pn,title):
        # Only annotate a product number when established by the product node.
        title=pn+" "+title
    return {"image_url":image,"thumbnail_url":image,"source_url":url,
            "title":title[:160],"source":urlsplit(url).hostname,
            "verification":"source_matched","_evidence":evidence}


def page_images(url,pn,name,manufacturer):
    from backend.ai import parts_ai_lookup as old
    from backend.ai import parts_visual_search as visual
    if not providers.public_https(url) or not visual.eligible_source(url) or old._is_category_or_search_url(url):
        return []
    try:
        from backend.ai.parts_page_cache import fetch
        raw,final=fetch(url)
        if not visual.eligible_source(final):
            return []
        found=extract_product_images(raw.decode("utf-8",errors="replace"),final,pn,name,manufacturer)
        if found:
            return found
    except (OSError,ValueError):
        log.info("Parts v3 direct page failed host=%s",urlsplit(url).hostname)
    # Render only operator-approved domains and only when explicitly enabled.
    try:
        from backend.ai.parts_page_cache import fetch
        raw,final=fetch(url,render=True)
        return extract_product_images(raw.decode("utf-8",errors="replace"),final,pn,name,manufacturer)
    except (OSError,ValueError):
        return []


def _review(p,pn,name,manufacturer):
    from backend.ai import parts_ai_lookup as old
    from backend.ai.parts_visual_search import component_agrees
    title=str(p.get("title") or "")[:160]
    url=str(p.get("source_url") or p.get("url") or "")
    image=str(p.get("image_url") or "")
    thumb=str(p.get("thumbnail_url") or image)
    if not providers.public_https(url) or not providers.public_https(image) or not old._is_usable_image_url(image):
        return None
    if not title or not _compatible(name,title,manufacturer):
        return None
    exact=any(old._photo_code_match(pn,x) for x in (title,urlsplit(url).path,urlsplit(image).path))
    if not exact and not component_agrees(name,title,manufacturer):
        return None
    # Do not put private or unresolved endpoints into browser-visible review URLs.
    from backend.ai.parts_visual_search import _public_address
    try:
        for u in (url,image,thumb):
            if providers.public_https(u):
                _public_address(urlsplit(u).hostname,443)
    except (OSError,ValueError):
        return None
    return {"title":title,"source_url":url,"image_url":image,
            "thumbnail_url":thumb if providers.public_https(thumb) else image,
            "source":urlsplit(url).hostname,"verification":"unverified"}


def image_previews(pn,name,manufacturer):
    """At most one image-provider request, only if product-page discovery was insufficient."""
    from backend.ai import parts_ai_lookup as old
    import os
    if not (os.getenv("SERPER_API_KEY") or os.getenv("SERPAPI_API_KEY") or providers.extra_configured()):
        return []
    # Search the exact identifier without over-constraining the component name.
    q=f'"{pn}"' if pn else name
    data=old._serper_post("images",{"q":q[:180]},os.getenv("SERPER_API_KEY","").strip(),timeout=6)
    hits=data.get("images") or []
    if not hits and name and name!=pn:
        data=old._serper_post("images",{"q":(pn+" "+name)[:180]},os.getenv("SERPER_API_KEY","").strip(),timeout=6)
    return [{"title":r.get("title",""),"source_url":r.get("link",""),"image_url":r.get("imageUrl",""),
             "thumbnail_url":r.get("thumbnailUrl","")} for r in (data.get("images") or [])[:30] if isinstance(r,dict)]


def select_supplier_previews(pn,name,manufacturer,previews,*,persist=True,rejected_digests=()):
    """Recover a small number of source-matched images without needing JSON-LD.

    An exact title and matching component are necessary. A recognized supplier
    plus exact product URL/image identifier, or matching pixels independently
    listed by two recognized suppliers, is sufficient source evidence.
    Vision is a bounded secondary check for the remaining supplier candidates.
    """
    from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
    from backend.storage import parts_visual_store as registry
    queue=[]
    seen=set()
    for raw in previews:
        if not isinstance(raw,dict):
            continue
        title=str(raw.get("title") or "")
        url=str(raw.get("source_url") or raw.get("url") or "")
        image=str(raw.get("image_url") or "")
        if not providers.public_https(url) or not providers.public_https(image):
            continue
        if not visual.supplier_host(url) or not visual.eligible_source(url) or old._is_category_or_search_url(url):
            continue
        from backend.ai.parts_intelligence import listing_matches
        exact_title=old._photo_code_match(pn,title)
        exact_image=old._photo_code_match(pn,urlsplit(image).path)
        exact_listing=listing_matches(pn,{**raw,"url":url})
        if not (exact_listing and (exact_title or exact_image)) or not visual.component_agrees(name,title,manufacturer) or not _compatible(name,title,manufacturer):
            continue
        if re.search(r"\b(?:fits|compatible with|replacement for|for use with)\b",title,re.I):
            continue
        if not old.photo_matches_product({"title":title,"source_url":url,"image_url":image},pn,name,manufacturer):
            continue
        # Use a supplier's registrable configured domain, not arbitrary subdomains.
        host=urlsplit(url).hostname.lower()
        from backend.storage.parts_supplier_registry import domain_for
        domain=domain_for(url)
        if not domain or (domain,image) in seen:
            continue
        seen.add((domain,image))
        exact_link=old._photo_code_match(pn,urlsplit(url).path)
        exact_image=old._photo_code_match(pn,urlsplit(image).path)
        brand_tokens=old._extract_tokens(manufacturer)
        brand_match=bool(brand_tokens and brand_tokens<=old._extract_tokens(title))
        queue.append((int(exact_link)+int(exact_image),brand_match,domain,raw,title,url,image))
    queue.sort(key=lambda r:(-r[0],not r[1]))
    def load(row):
        strength,brand,domain,raw,title,url,image=row
        try:
            jpeg,digest,w,h=visual.prepare_image(image)
            if digest in rejected_digests:
                return None
            # No thumbnail substitution for automatically accepted photos.
            return strength,brand,domain,digest,jpeg,w,h,title,url,image
        except (OSError,ValueError):
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        checked=[x for x in pool.map(load,queue[:10]) if x]
    by_digest={}
    for row in checked:
        by_digest.setdefault(row[3],[]).append(row)
    ranked=[]
    vision_calls=0
    for digest,group in by_digest.items():
        strength,brand,domain,_,jpeg,w,h,title,url,image=group[0]
        corroborated=len({r[2] for r in group})>=2
        verdict=None
        if not strength and not corroborated:
            if not brand or vision_calls>=2:
                continue
            vision_calls+=1
            # Component recognition is supporting evidence only, not SKU recognition.
            verdict=visual.inspect_image(jpeg,name)
            if verdict!="match":
                continue
        photo={"image_url":image,"thumbnail_url":image,"source_url":url,"title":title[:160],
               "source":urlsplit(url).hostname,"verification":"source_matched"}
        asset=registry.snapshot(jpeg,url) if persist else None
        if asset:
            photo["asset_id"]=asset
        ranked.append((strength*10+int(corroborated)*15+int(brand)*3+int(min(w,h)>=300),digest,visual.image_signature(jpeg),w/max(h,1),photo))
    ranked.sort(key=lambda r:-r[0])
    log.info("Parts v3 supplier preview selection: eligible=%d loaded=%d accepted=%d vision=%d",len(queue),len(checked),len(ranked),vision_calls)
    from backend.ai.parts.image_evidence import select_unique
    return select_unique([r[1:] for r in ranked],3)


def search(pn,name,manufacturer,candidates,web_results=(),source_urls=(),*,force=False,cross_refs=(),review=None,persist=True):
    from backend.ai import parts_ai_lookup as old
    from backend.ai import parts_visual_search as visual
    from backend.storage import parts_visual_store as registry
    known=old.confirmed_identity(pn,name)
    if known:
        name=known[0]
    if not pn or not name:
        return []
    from backend.storage import parts_intelligence_store as intelligence
    rejected=intelligence.rejected(pn,name,manufacturer)
    rejected_digests=intelligence.rejected_digests(pn,name,manufacturer)
    cached=[p for p in (registry.get_gallery(pn,name,manufacturer) or []) if p.get("image_url") not in rejected] if persist else []
    from backend.ai.parts.image_evidence import select_unique
    if known:
        cached=old.filter_product_photos(cached,pn,name,manufacturer)
    if cached and not force:
        return cached
    if not _SLOTS.acquire(timeout=1):
        return cached
    started=time.monotonic()
    try:
        urls=list(dict.fromkeys(u for u in list(source_urls or [])+
            [r.get("url","") for r in web_results or []]+[p.get("source_url","") for p in candidates or []]
            if providers.public_https(u) and visual.eligible_source(u) and not old._is_category_or_search_url(u)))
        urls.sort(key=lambda u:not old._photo_code_match(pn,urlsplit(u).path))
        with ThreadPoolExecutor(max_workers=3) as pool:
            pages=[p for group in pool.map(lambda u:page_images(u,pn,name,manufacturer),urls[:6]) for p in group]
        unique=list({p["image_url"]:p for p in reversed(pages)}.values())
        def check(p):
            try:
                if p["image_url"] in rejected:
                    return None
                jpeg,digest,w,h=visual.prepare_image(p["image_url"])
                if digest in rejected_digests:
                    return None
                photo={k:v for k,v in p.items() if not k.startswith("_")}
                if not old.photo_matches_product(photo,pn,name,manufacturer):
                    return None
                asset=registry.snapshot(jpeg,photo["source_url"]) if persist else None
                if asset:
                    photo["asset_id"]=asset
                return digest,visual.image_signature(jpeg),w/max(h,1),photo
            except (OSError,ValueError):
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            checked=[r for r in pool.map(check,unique[:16]) if r]
        accepted=select_unique(checked,3)
        previews=[]
        recovery_urls=[]
        if not accepted:
            # Image search can discover product pages that organic search missed.
            # Re-open those pages and establish product-level evidence instead of
            # treating all image search hits as permanently unverified.
            previews=list(candidates or [])+list(web_results or [])+image_previews(pn,name,manufacturer)
            ranked=[]
            seen_urls=set(urls[:6])
            for raw in previews:
                u=str(raw.get("source_url") or raw.get("url") or "")
                title=str(raw.get("title") or "")
                if (u in seen_urls or not providers.public_https(u) or not visual.eligible_source(u)
                        or old._is_category_or_search_url(u) or not _compatible(name,title,manufacturer)):
                    continue
                exact=old._photo_code_match(pn,title) or old._photo_code_match(pn,urlsplit(u).path)
                if not exact and not visual.component_agrees(name,title,manufacturer):
                    continue
                seen_urls.add(u)
                ranked.append((not exact,not visual.supplier_host(u),u))
            recovery_urls=[u for _,__,u in sorted(ranked)[:4]]
            with ThreadPoolExecutor(max_workers=3) as pool:
                recovered=[p for group in pool.map(lambda u:page_images(u,pn,name,manufacturer),recovery_urls) for p in group]
            recovery_unique=list({p["image_url"]:p for p in recovered}.values())
            with ThreadPoolExecutor(max_workers=4) as pool:
                checked=[r for r in pool.map(check,recovery_unique[:12]) if r]
            accepted=select_unique(checked,3)
            log.info("Parts v3 image recovery: pages=%d bound=%d accepted=%d",len(recovery_urls),len(recovery_unique),len(accepted))
        if not accepted:
            accepted=select_supplier_previews(pn,name,manufacturer,[p for p in previews if p.get("image_url") not in rejected],persist=persist,rejected_digests=rejected_digests)
        if accepted and persist:
            registry.save_gallery(pn,name,manufacturer,accepted,durable=True)
        elif not accepted and review is not None:
            # Never persist preview hits, even if their title looks exact.
            seen=set()
            for raw in previews:
                p=_review(raw,pn,name,manufacturer)
                if p and p["image_url"] not in seen and p["image_url"] not in rejected:
                    seen.add(p["image_url"]);review.append(p)
                    if len(review)>=12:
                        break
        log.info("Parts v3: pages=%d bound=%d accepted=%d review=%d elapsed_ms=%d",
                 min(len(urls),6)+len(recovery_urls),len(unique),len(accepted),len(review or []),int((time.monotonic()-started)*1000))
        intelligence.event("images","accepted" if accepted else "review" if review else "empty",int((time.monotonic()-started)*1000),len(accepted))
        return accepted or cached
    finally:
        _SLOTS.release()
