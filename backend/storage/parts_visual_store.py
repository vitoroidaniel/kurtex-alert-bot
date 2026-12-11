"""Verified gallery registry, with optional rights-authorized private S3 snapshots."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

from backend.storage.db import read_conn, write_tx
from backend.storage import attachment_bucket

log = logging.getLogger(__name__)
REGISTRY_VERSION = "visual-v2.2"
REMOTE_TTL = 7 * 86400
SOURCE_TTL = 12 * 3600
SNAPSHOT_TTL = 30 * 86400
MAX_SNAPSHOT = 1024 * 1024
PREFIX = "parts-visual/v2"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS parts_visual_gallery (
        identity TEXT PRIMARY KEY, photos_json TEXT NOT NULL, checked_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS parts_visual_assets (
        digest TEXT PRIMARY KEY, size INTEGER NOT NULL, source_url TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_parts_visual_gallery_expiry ON parts_visual_gallery(expires_at)",
)


def identity_key(pn, name, manufacturer):
    from backend.storage.parts_manual_store import normalize_part_number
    def norm(value):
        return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))
    return hashlib.sha256(json.dumps([REGISTRY_VERSION, normalize_part_number(pn), norm(name), norm(manufacturer)], separators=(",",":")).encode()).hexdigest()


def _schema(db):
    for statement in SCHEMA:
        db.execute(statement)


def _copy_allowed(source_url):
    # Explicit operator-maintained allowlist of sources whose copying rights
    # have been established. Search ranking domains do not imply permission.
    configured = [x.strip().lower() for x in os.getenv("PARTS_VISUAL_COPY_DOMAINS", "").split(",")]
    host = (urlsplit(source_url).hostname or "").lower()
    return any(d and (host == d or host.endswith("." + d)) for d in configured)


def snapshot(jpeg, source_url):
    if not attachment_bucket.enabled() or not _copy_allowed(source_url) or not 0 < len(jpeg) <= MAX_SNAPSHOT:
        return None
    digest = hashlib.sha256(jpeg).hexdigest()
    try:
        with write_tx() as db:
            _schema(db)
            known = db.execute("SELECT digest FROM parts_visual_assets WHERE digest=?", (digest,)).fetchone()
        if not known:
            attachment_bucket._verified_put(PREFIX + "/" + digest + ".jpg", jpeg, "image/jpeg")
            with write_tx() as db:
                db.execute("INSERT OR IGNORE INTO parts_visual_assets VALUES(?,?,?,?)", (digest,len(jpeg),source_url,int(time.time())))
        return digest
    except Exception:
        log.warning("Visual snapshot storage unavailable")
        return None


def get_gallery(pn, name, manufacturer):
    try:
        with read_conn() as db:
            row = db.execute("SELECT photos_json,expires_at FROM parts_visual_gallery WHERE identity=?", (identity_key(pn,name,manufacturer),)).fetchone()
        if row and row["expires_at"] > time.time():
            photos = json.loads(row["photos_json"])
            return photos if isinstance(photos,list) else []
    except Exception:
        pass
    return None


def save_gallery(pn, name, manufacturer, photos, *, durable=False):
    if not photos:
        return
    try:
        now = int(time.time())
        ttl = SOURCE_TTL if any(p.get("verification")=="source_matched" for p in photos) else (SNAPSHOT_TTL if all(p.get("asset_id") for p in photos) else REMOTE_TTL)
        # v3 saved catalog references are not transient search-cache entries.
        # Links can still become unavailable remotely; explicit refresh revalidates them.
        if durable:
            ttl = 10 * 365 * 86400
        with write_tx() as db:
            _schema(db)
            db.execute("DELETE FROM parts_visual_gallery WHERE expires_at<?", (now,))
            db.execute("""INSERT INTO parts_visual_gallery VALUES(?,?,?,?)
                ON CONFLICT(identity) DO UPDATE SET photos_json=excluded.photos_json,
                    checked_at=excluded.checked_at,expires_at=excluded.expires_at""",
                (identity_key(pn,name,manufacturer),json.dumps(photos[:6]),now,now+ttl))
    except Exception:
        log.warning("Visual gallery registry unavailable")


def invalidate_gallery(pn,name,manufacturer):
    try:
        with write_tx() as db:
            _schema(db)
            db.execute("DELETE FROM parts_visual_gallery WHERE identity=?",(identity_key(pn,name,manufacturer),))
    except Exception:
        log.warning("Could not invalidate visual gallery")


def legacy_source_matches(item):
    # Only grandfather catalog entries created before the v2 production cutover.
    # New client submissions can never acquire verification via this path.
    cutoff=os.getenv("PARTS_VISUAL_LEGACY_CUTOFF","").strip()
    created=str(item.get("created_at") or "").replace("T"," ")[:19]
    if not cutoff or not created or created>=cutoff:
        return []
    from backend.ai import parts_ai_lookup as old
    from backend.ai.parts_visual_search import supplier_host,spec_conflict
    pn,name,brand=item.get("part_number",""),item.get("name",""),item.get("manufacturer","")
    if not brand:
        return []
    out=[]
    for p in old.filter_product_photos(item.get("photos",[]),pn,name,brand):
        title=p.get("title","")
        if not supplier_host(p.get("source_url","")) or not old._photo_code_match(pn,title):
            continue
        if not old._extract_tokens(brand)<=old._extract_tokens(title) or spec_conflict(name,title):
            continue
        expected=old._extract_tokens(name)-old._extract_tokens(brand)-old._extract_tokens(pn)
        if not expected.intersection(old._extract_tokens(title)):
            continue
        out.append({**p,"verification":"source_matched"})
    return out[:6]


def _present_photos(item, photos):
    from backend.ai import parts_ai_lookup as lookup
    pn,name,brand=item.get("part_number",""),item.get("name",""),item.get("manufacturer","")
    if lookup.confirmed_identity(pn,name):
        photos=lookup.filter_product_photos(photos,pn,name,brand)
    if not photos:
        photos=legacy_source_matches(item)
    result = []
    for p in photos:
        if not isinstance(p,dict) or not p.get("image_url"):
            continue
        entry = {k:p[k] for k in ("image_url","thumbnail_url","source_url","title","source","verification") if k in p}
        asset = p.get("asset_id")
        if isinstance(asset,str) and re.fullmatch(r"[a-f0-9]{64}",asset):
            if attachment_bucket.enabled() and _copy_allowed(p.get("source_url","")):
                entry["display_url"] = "/api/parts-manual/visual-assets/" + asset
            else:
                # No longer licensed/configured: do not serve the saved copy.
                continue
        result.append(entry)
    return {**item,"photos":result}


def present_many(items):
    from backend.ai.parts_visual_search import enabled
    from backend.storage.parts_manual_photos import list_many
    if not items:
        return items
    manual=list_many([i["id"] for i in items if i.get("id")])
    if not enabled():
        return [{**i,"photos":manual.get(i.get("id"),[])+list(i.get("photos") or [])} for i in items]
    keys = [identity_key(i.get("part_number",""),i.get("name",""),i.get("manufacturer","")) for i in items]
    galleries = {}
    rejected = {}
    try:
        with read_conn() as db:
            for start in range(0,len(keys),400):
                batch = keys[start:start+400]
                for row in db.execute("SELECT identity,photos_json FROM parts_visual_gallery WHERE expires_at>? AND identity IN ("+",".join("?" for _ in batch)+")",(int(time.time()),*batch)):
                    photos=json.loads(row["photos_json"])
                    if isinstance(photos,list):
                        galleries[row["identity"]]=photos
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='parts_image_feedback'").fetchone():
                    for row in db.execute("SELECT identity,image_url FROM parts_image_feedback WHERE decision='rejected' AND identity IN ("+",".join("?" for _ in batch)+")",batch):
                        rejected.setdefault(row["identity"],set()).add(row["image_url"])
    except Exception:
        log.debug("Visual gallery table unavailable")
    result=[]
    for item,key in zip(items,keys):
        view=_present_photos(item,galleries.get(key,[]))
        view["photos"]=[p for p in view["photos"] if p.get("image_url") not in rejected.get(key,set())]
        user_photos=manual.get(item.get("id"),[])
        seen={p["image_url"] for p in user_photos}
        view["photos"]=user_photos+[p for p in view["photos"] if p["image_url"] not in seen]
        result.append(view)
    return result


def present(item):
    return present_many([item])[0] if item else item


def read_asset(digest):
    if not re.fullmatch(r"[a-f0-9]{64}",digest) or not attachment_bucket.enabled():
        return None
    try:
        with read_conn() as db:
            row = db.execute("SELECT size,source_url FROM parts_visual_assets WHERE digest=?", (digest,)).fetchone()
        if not row or not _copy_allowed(row["source_url"]) or not 0 < row["size"] <= MAX_SNAPSHOT:
            return None
        body = attachment_bucket.client().get_object(Bucket=attachment_bucket.bucket(),Key=PREFIX+"/"+digest+".jpg")["Body"]
        try:
            data = body.read(row["size"]+1)
        finally:
            body.close()
        if len(data)!=row["size"] or hashlib.sha256(data).hexdigest()!=digest:
            return None
        return data
    except Exception:
        log.warning("Visual snapshot read unavailable")
        return None
