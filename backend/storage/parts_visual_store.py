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
REMOTE_TTL = 12 * 3600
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


def save_gallery(pn, name, manufacturer, photos):
    if not photos:
        return
    try:
        now = int(time.time())
        ttl = SNAPSHOT_TTL if all(p.get("asset_id") for p in photos) else REMOTE_TTL
        with write_tx() as db:
            _schema(db)
            db.execute("DELETE FROM parts_visual_gallery WHERE expires_at<?", (now,))
            db.execute("""INSERT INTO parts_visual_gallery VALUES(?,?,?,?)
                ON CONFLICT(identity) DO UPDATE SET photos_json=excluded.photos_json,
                    checked_at=excluded.checked_at,expires_at=excluded.expires_at""",
                (identity_key(pn,name,manufacturer),json.dumps(photos[:6]),now,now+ttl))
    except Exception:
        log.warning("Visual gallery registry unavailable")


def present(item):
    """Use server-recorded accepted photos, never client assertions or old search results."""
    from backend.ai.parts_visual_search import enabled
    if not item or not enabled():
        return item
    photos = get_gallery(item.get("part_number",""),item.get("name",""),item.get("manufacturer","")) or []
    result = []
    for p in photos:
        # Remote URLs remain original provenance; snapshots have stable local delivery.
        entry = {k:p[k] for k in ("image_url","thumbnail_url","source_url","title","source") if k in p}
        asset = p.get("asset_id")
        if isinstance(asset,str) and re.fullmatch(r"[a-f0-9]{64}",asset):
            entry["display_url"] = "/api/parts-manual/visual-assets/" + asset
        result.append(entry)
    return {**item,"photos":result}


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
