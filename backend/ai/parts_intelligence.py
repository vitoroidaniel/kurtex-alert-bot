"""Product evidence resolver and deterministic supplier offers.

Only source-bound Product nodes establish exact identity. Alternate codes
need an explicit cross-reference label, not a coincidental mention or SKU.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import re
from urllib.parse import urlsplit

log=logging.getLogger(__name__)


def matching_products(html,url,pn,name="",manufacturer=""):
    from backend.ai import parts_ai_lookup as old, parts_engine_v3 as engine, parts_visual_search as visual
    if not visual.supplier_host(url) or old._is_category_or_search_url(url) or len(old.normalize_part_number(pn))<4:
        return []
    # A numeric editor placeholder is not a component name.
    if old.normalize_part_number(name)==old.normalize_part_number(pn):
        name=""
    parser=old._PartPageParser(url)
    parser.feed(html)
    rows=[]
    products=list(engine._products(parser.json_ld_raw))
    for p in products:
        title=str(p.get("name") or "").strip()
        mpn=str(p.get("mpn") or "").strip()
        brand=p.get("brand") or ""
        brand=str(brand.get("name") or "") if isinstance(brand,dict) else str(brand)
        if not title or (mpn and old.normalize_part_number(mpn)!=old.normalize_part_number(pn)):
            continue
        if not mpn and not old._photo_code_match(pn,title):
            continue
        if not engine._compatible(name or title,title,manufacturer) or re.search(r"\b(?:fits|compatible with|replacement for|for use with)\b",title,re.I):
            continue
        if name and name!=pn and not visual.component_agrees(name,title,manufacturer):
            continue
        if manufacturer and brand and not old._extract_tokens(manufacturer)<=old._extract_tokens(brand+" "+title):
            continue
        if not old.component_families(title) and not name and not mpn:
            continue
        # Product-level metadata can supply a missing structured offer only
        # when the page has one product and the page title identifies it.
        if len(products)==1 and not p.get("offers"):
            meta=parser.meta
            page_title=meta.get("og:title") or parser.title
            price=meta.get("product:price:amount") or meta.get("og:price:amount")
            currency=meta.get("product:price:currency") or meta.get("og:price:currency")
            if (price and currency and old._photo_code_match(pn,page_title)
                and meta.get("og:type","").lower() in ("product","product.item")
                and engine._compatible(title,page_title,brand)):
                p={**p,"offers":{"@type":"Offer","price":price,"priceCurrency":currency,
                    "availability":meta.get("product:availability",""),"itemCondition":meta.get("product:condition","")}}
        rows.append({"url":url,"title":title[:160],"manufacturer":brand[:80],"mpn":mpn,"product":p})
    # Product-specific OpenGraph metadata is a valid independent source when
    # JSON-LD is absent, not when an explicit conflicting Product node exists.
    if not products:
        meta=parser.meta
        title=str(meta.get("og:title") or parser.title or "").strip()
        mpn=str(meta.get("product:mpn") or meta.get("mpn") or "").strip()
        exact=(old.normalize_part_number(mpn)==old.normalize_part_number(pn)) if mpn else (old._photo_code_match(pn,title) or old._photo_code_match(pn,urlsplit(url).path))
        if (meta.get("og:type","").lower() in ("product","product.item") and title and exact
            and old.component_families(title) and engine._compatible(name or title,title,manufacturer)
            and not re.search(r"\b(?:fits|compatible with|replacement for|for use with)\b",title,re.I)
            and (not name or name==pn or visual.component_agrees(name,title,manufacturer))):
            brand=meta.get("product:brand","")
            if manufacturer and brand and not old._extract_tokens(manufacturer)<=old._extract_tokens(brand+" "+title):
                return rows
            p={"@type":"Product","name":title,"mpn":mpn,"brand":brand,"description":meta.get("og:description") or meta.get("description") or ""}
            price=meta.get("product:price:amount") or meta.get("og:price:amount")
            currency=meta.get("product:price:currency") or meta.get("og:price:currency")
            if price and currency:
                p["offers"]={"@type":"Offer","price":price,"priceCurrency":currency,"availability":meta.get("product:availability",""),"itemCondition":meta.get("product:condition","")}
            rows.append({"url":url,"title":title[:160],"manufacturer":brand[:80],"mpn":mpn,"product":p,"evidence":"product_meta"})
    return rows


def collect(pn,name,manufacturer,web_results=(),source_urls=()):
    from backend.ai import parts_ai_lookup as old, parts_visual_search as visual
    urls=list(dict.fromkeys(u for u in list(source_urls or [])+[r.get("url","") for r in web_results or []]
                            if visual.supplier_host(u) and not old._is_category_or_search_url(u)))
    from backend.storage.parts_supplier_registry import priority_for
    urls.sort(key=lambda u:(not old._photo_code_match(pn,urlsplit(u).path),-priority_for(u)))
    def load(url):
        try:
            from backend.ai.parts_page_cache import fetch
            raw,final=fetch(url,supplier_only=True)
            matches=matching_products(raw.decode("utf-8",errors="replace"),final,pn,name,manufacturer)
            if matches:
                return matches
        except (OSError,ValueError,TypeError):
            pass
        try:
            from backend.ai.parts_page_cache import fetch
            raw,final=fetch(url,supplier_only=True,render=True)
            return matching_products(raw.decode("utf-8",errors="replace"),final,pn,name,manufacturer)
        except (OSError,ValueError,TypeError):
            return []
    with ThreadPoolExecutor(max_workers=3) as pool:
        return [p for group in pool.map(load,urls[:8]) for p in group]


def resolve_identity(pn,rows):
    from backend.ai import parts_ai_lookup as old
    if not rows:
        return None
    # Contradictory product types or manufacturers require human reconciliation.
    families=[old.component_families(r["title"]) for r in rows]
    nonempty=[f for f in families if f]
    if nonempty and not set.intersection(*nonempty):
        return None
    brands={str(r.get("manufacturer") or "").casefold().strip() for r in rows if r.get("manufacturer")}
    if len(brands)>1:
        return None
    row=next((r for r in rows if r.get("mpn")),rows[0])
    title=row["title"]
    if old._PHOTO_OFF_TOPIC.search(title):
        return None
    return {"name":title,"manufacturer":row["manufacturer"],"category":old._guess_category(title),
            "sources":[{"title":r["title"],"url":r["url"],"source":urlsplit(r["url"]).hostname} for r in rows[:8]]}


def listing_matches(pn,row):
    """Exact listing identity from title, product URL or an explicitly labelled MPN.

    A number mentioned in arbitrary description text is not a product identifier.
    Reject conflicting explicit MPNs even if a title contains the requested code.
    """
    from backend.ai import parts_ai_lookup as old
    title=str(row.get("title") or "")
    url=str(row.get("url") or row.get("source_url") or "")
    snippet=str(row.get("snippet") or "")
    attrs=row.get("attributes") or {}
    codes=[]
    if isinstance(attrs,dict):
        codes.extend(str(v).strip() for k,v in attrs.items() if str(k).lower().strip() in ("mpn","manufacturer part number"))
    codes.extend(re.findall(r"\b(?:MPN|manufacturer part number)\s*(?:#\s*:?\s*|:|=)\s*([A-Za-z0-9][A-Za-z0-9._/-]{3,40})(?![A-Za-z0-9._/-])",snippet,re.I))
    if codes:
        return all(old.normalize_part_number(c)==old.normalize_part_number(pn) for c in codes)
    return old._photo_code_match(pn,title) or old._photo_code_match(pn,urlsplit(url).path)


def corroborate_identity(pn,rows):
    """Fallback for catalogs without accessible Product markup: two independent
    recognized supplier titles, an exact identifier and the same component family.
    Do not infer brand, fitment or specifications from this weaker evidence.
    """
    from backend.ai import parts_ai_lookup as old, parts_visual_search as visual, parts_engine_v3 as engine
    groups={}
    for r in rows:
        title=str(r.get("title") or "")
        url=str(r.get("url") or "")
        if not visual.supplier_host(url) or old._is_category_or_search_url(url) or not listing_matches(pn,r):
            continue
        family=old.component_families(title)
        if len(family)!=1 or not engine._compatible(title,title) or re.search(r"\b(?:fits|compatible with|replacement for|for use with)\b",title,re.I):
            continue
        host=urlsplit(url).hostname.lower()
        from backend.storage.parts_supplier_registry import domain_for
        domain=domain_for(url) or host
        groups.setdefault(next(iter(family)),{})[domain]=r
    if len(groups)!=1:
        return None
    hits=list(next(iter(groups.values())).values())
    if len(hits)<2:
        return None
    title=next((r["title"] for r in hits if old._photo_code_match(pn,r["title"])),hits[0]["title"])[:160]
    # Only expose a brand when two independent listings explicitly label the same one.
    brands=[]
    for r in hits:
        attrs=r.get("attributes") or {}
        brand=next((str(v).strip() for k,v in attrs.items() if str(k).lower().strip() in ("brand","manufacturer")), "") if isinstance(attrs,dict) else ""
        if not brand:
            match=re.search(r"\bBrand\s*:\s*([A-Za-z0-9][A-Za-z0-9 .&-]{0,40})(?=\s*(?:\||;|\n|$))",str(r.get("snippet") or ""),re.I)
            brand=match.group(1).strip() if match else ""
        if not brand:
            # A recognized manufacturer explicitly named in two independent titles is evidence.
            match=re.search(r"\b(Bendix|Haldex|Meritor|Automann|Firestone|Cummins|Donaldson|Fleetguard|Hendrickson|Stemco|SKF|Thermo King|Carrier Transicold|Wabco|Grote|Phillips|Truck-Lite)\b",str(r.get("title") or ""),re.I)
            brand=match.group(1) if match else ""
        if brand:
            brands.append(brand)
    if len({b.casefold() for b in brands})>1:
        return None
    manufacturer=brands[0] if len(brands)>=2 else ""
    return {"name":title,"manufacturer":manufacturer,"category":old._guess_category(title),
            "sources":[{"title":r["title"],"url":r["url"],"source":urlsplit(r["url"]).hostname} for r in hits[:8]],
            "confidence":"corroborated"}


def cross_references(pn,rows):
    from backend.ai import parts_ai_lookup as old
    result={}
    if rows and not resolve_identity(pn,rows):
        return []
    for row in rows:
        props=row["product"].get("additionalProperty") or []
        if isinstance(props,dict):
            props=[props]
        for prop in props:
            if not isinstance(prop,dict):
                continue
            label=str(prop.get("name") or "").strip().lower()
            if not re.fullmatch(r"(?:oem |oe |manufacturer )?(?:cross[- ]?references?|alternate part numbers?|replaces|supersedes|superseded by)",label):
                continue
            value=prop.get("value")
            values=value if isinstance(value,list) else re.split(r"[,;\n]+",str(value or ""))
            for v in values[:30]:
                v=str(v).strip()
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{3,40}",v) or not re.search(r"\d",v):
                    continue
                code=old.normalize_part_number(v)
                if code==old.normalize_part_number(pn):
                    continue
                result.setdefault(code,{"part_number":v,"relationship":label,"source_url":row["url"]})
    return list(result.values())[:20]


def offers(rows):
    from backend.ai import parts_ai_lookup as old
    out={}
    if rows and not resolve_identity("",rows):
        return []
    stamp=datetime.now(timezone.utc).isoformat()
    for row in rows:
        p=row["product"]
        raw=p.get("offers")
        if isinstance(raw,list):
            raw=raw[0] if len(raw)==1 else None
        if not isinstance(raw,dict) or str(raw.get("@type","")).lower().rsplit("/",1)[-1]!="offer":
            continue
        if str(raw.get("priceCurrency","")).upper()!="USD" or raw.get("eligibleQuantity") or raw.get("priceSpecification"):
            continue
        if re.search(r"\b(?:used|remanufactured|rebuilt|core charge|refurbished)\b",row["title"],re.I):
            continue
        condition=str(raw.get("itemCondition") or p.get("itemCondition") or "").rsplit("/",1)[-1]
        if condition and condition.lower() not in ("newcondition","new"):
            continue
        amount=raw.get("price")
        if isinstance(amount,bool) or not re.fullmatch(r"\d{1,5}(?:\.\d{1,2})?",str(amount)):
            continue
        amount=float(amount)
        if not 1<=amount<=25000:
            continue
        host=urlsplit(row["url"]).hostname
        quote={"shop":old._format_shop_name(row["url"]),"price":old._fmt_usd(amount),"price_num":amount,
               "url":row["url"],"source":host,"origin":"distributor","currency":"USD",
               "observed_at":stamp,"availability":str(raw.get("availability") or "").rsplit("/",1)[-1][:40],
               "condition":condition or "unspecified"}
        # Conflicting prices from the same supplier are not silently averaged.
        if host in out and out[host] and out[host]["price_num"]!=amount:
            out[host]=None
        elif host not in out:
            out[host]=quote
    return sorted((v for v in out.values() if v),key=lambda q:q["price_num"])
