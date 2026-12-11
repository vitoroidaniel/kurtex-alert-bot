"""Normalize and rank discovery evidence without promoting search snippets to facts."""
from urllib.parse import urlsplit,urlunsplit,parse_qsl,urlencode
from backend.storage.parts_supplier_registry import domain_for,priority_for
from .identity import _photo_code_match,exact_identity_evidence,_is_category_or_search_url

def canonical_url(url):
    try:
        p=urlsplit(url)
        if p.scheme!="https" or not p.hostname or p.username or p.password or p.port not in (None,443):
            return ""
        query=urlencode([(k,v) for k,v in parse_qsl(p.query,keep_blank_values=True) if k.lower() not in ("srsltid","gclid","fbclid") and not k.lower().startswith("utm_")])
        return urlunsplit(("https",p.netloc.lower(),p.path,query,""))
    except (ValueError,TypeError):
        return ""

def sufficient_discovery(pn,name,rows):
    exact=exact_identity_evidence(pn,rows,name)
    sources={domain_for(r.get("url","")) for r in exact}
    return len(exact)>=6 and len(sources-{None})>=3

def merge_results(pn,name,rows):
    unique={}
    for r in rows:
        url=canonical_url(r.get("url",""))
        if not url or _is_category_or_search_url(url):
            continue
        item={**r,"url":url}
        prior=unique.get(url)
        if prior:
            for k,v in item.items():
                if v and not prior.get(k):
                    prior[k]=v
        else:
            unique[url]=item
    def rank(r):
        exact=_photo_code_match(pn,r.get("title","")) or _photo_code_match(pn,urlsplit(r["url"]).path)
        return (not exact,not bool(domain_for(r["url"])),-priority_for(r["url"]),not bool(r.get("image_url")))
    return sorted(unique.values(),key=rank)[:24]
