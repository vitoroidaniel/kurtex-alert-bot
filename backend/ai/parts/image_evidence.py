"""Conservative image deduplication and separate documented alternate galleries."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

def select_unique(rows,limit=3):
    """Deduplicate exact normalized pixels and near-identical views of the same SKU.

    Rows: (digest, difference_hash, aspect_ratio, photo). Flat/low-entropy
    signatures and substantial aspect changes never trigger near deduplication.
    """
    selected=[]
    digests=set()
    for digest,signature,aspect,photo in rows:
        if digest in digests:
            continue
        digests.add(digest)
        if signature is not None and 4<=signature.bit_count()<=60:
            if any(other is not None and 4<=other.bit_count()<=60
                   and abs(aspect-ar)<0.12 and (signature^other).bit_count()<=3
                   for _,other,ar,_ in selected):
                continue
        selected.append((digest,signature,aspect,photo))
        if len(selected)>=limit:
            break
    return [p for _,__,___,p in selected]


def alternate_gallery(pn,name,manufacturer,code,store=None):
    """Search only a source-documented reference, and never mix it into the primary gallery."""
    if store is None:
        from backend.storage import parts_intelligence_store as store
    from backend.ai import parts_ai_lookup as lookup,parts_engine_v3 as engine,parts_visual_search as visual
    refs=store.evidence(pn,name,manufacturer)["cross_references"]
    evidence=next((r for r in refs if lookup.normalize_part_number(r["part_number"])==lookup.normalize_part_number(code)),None)
    if not evidence or lookup.normalize_part_number(code)==lookup.normalize_part_number(pn):
        raise ValueError("A documented alternate part number is required")
    code=evidence["part_number"]
    cache_key=[store.identity(pn,name,manufacturer),code,evidence["source_url"]]
    cached=store.cache_get("alternate-photo-v1",cache_key)
    if isinstance(cached,list):
        return cached
    rows,_=lookup.search_part_web(code,name,"")
    urls=list(dict.fromkeys(r.get("url","") for r in rows if visual.supplier_host(r.get("url",""))))[:4]
    with ThreadPoolExecutor(max_workers=2) as pool:
        candidates=[p for group in pool.map(lambda u:engine.page_images(u,code,name,""),urls) for p in group]
    checked=[]
    for p in candidates[:8]:
        try:
            if not lookup.photo_matches_product(p,code,name,""):
                continue
            jpeg,digest,w,h=visual.prepare_image(p["image_url"])
            photo={k:v for k,v in p.items() if not k.startswith("_")}
            photo.update(verification="cross_reference",reference_number=code,reference_source=evidence["source_url"])
            checked.append((digest,visual.image_signature(jpeg),w/max(h,1),photo))
        except (OSError,ValueError):
            continue
    result=select_unique(checked,3)
    if result:
        store.cache_put("alternate-photo-v1",cache_key,result,86400)
    return result
