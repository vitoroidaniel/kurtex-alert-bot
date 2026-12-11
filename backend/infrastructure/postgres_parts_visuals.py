"""Native PostgreSQL verified parts gallery and private object snapshots."""
import hashlib
import json
import logging
import re
import time

from backend.storage import attachment_bucket
from backend.storage.parts_visual_store import (
    identity_key,_copy_allowed,_present_photos,REMOTE_TTL,SOURCE_TTL,
    SNAPSHOT_TTL,MAX_SNAPSHOT,PREFIX,
)
log=logging.getLogger(__name__)

class PostgresPartsVisuals:
    def __init__(self,catalog,photos):
        self.catalog=catalog
        self.photos=photos

    def snapshot(self,jpeg, source_url):
        if not attachment_bucket.enabled() or not _copy_allowed(source_url) or not 0 < len(jpeg) <= MAX_SNAPSHOT:
            return None
        digest = hashlib.sha256(jpeg).hexdigest()
        try:
            with self.catalog.write_tx() as db:

                known = db.execute("SELECT digest FROM parts_visual_assets WHERE digest=%s", (digest,)).fetchone()
            if not known:
                attachment_bucket._verified_put(PREFIX + "/" + digest + ".jpg", jpeg, "image/jpeg")
                with self.catalog.write_tx() as db:
                    db.execute("INSERT INTO parts_visual_assets (digest,size,source_url,created_at) VALUES(%s,%s,%s,%s) ON CONFLICT(digest) DO NOTHING", (digest,len(jpeg),source_url,int(time.time())))
            return digest
        except Exception:
            log.warning("Visual snapshot storage unavailable")
            return None

    def get_gallery(self,pn, name, manufacturer):
        try:
            with self.catalog.read_conn() as db:
                row = db.execute("SELECT photos_json,expires_at FROM parts_visual_gallery WHERE identity=%s", (identity_key(pn,name,manufacturer),)).fetchone()
            if row and row["expires_at"] > time.time():
                photos = json.loads(row["photos_json"])
                return photos if isinstance(photos,list) else []
        except Exception:
            pass
        return None

    def save_gallery(self,pn, name, manufacturer, photos):
        if not photos:
            return
        try:
            now = int(time.time())
            ttl = SOURCE_TTL if any(p.get("verification")=="source_matched" for p in photos) else (SNAPSHOT_TTL if all(p.get("asset_id") for p in photos) else REMOTE_TTL)
            with self.catalog.write_tx() as db:

                db.execute("DELETE FROM parts_visual_gallery WHERE expires_at<%s", (now,))
                db.execute("""INSERT INTO parts_visual_gallery (identity,photos_json,checked_at,expires_at) VALUES(%s,%s,%s,%s)
                    ON CONFLICT(identity) DO UPDATE SET photos_json=excluded.photos_json,
                        checked_at=excluded.checked_at,expires_at=excluded.expires_at""",
                    (identity_key(pn,name,manufacturer),json.dumps(photos[:6]),now,now+ttl))
        except Exception:
            log.warning("Visual gallery registry unavailable")

    def invalidate_gallery(self,pn,name,manufacturer):
        try:
            with self.catalog.write_tx() as db:

                db.execute("DELETE FROM parts_visual_gallery WHERE identity=%s",(identity_key(pn,name,manufacturer),))
        except Exception:
            log.warning("Could not invalidate visual gallery")

    def present_many(self,items):
        from backend.ai.parts_visual_search import enabled
        if not items:
            return items
        manual=self.photos.list_many([i["id"] for i in items if i.get("id")])
        if not enabled():
            return [{**i,"photos":manual.get(i.get("id"),[])+list(i.get("photos") or [])} for i in items]
        keys = [identity_key(i.get("part_number",""),i.get("name",""),i.get("manufacturer","")) for i in items]
        galleries = {}
        try:
            with self.catalog.read_conn() as db:
                for start in range(0,len(keys),400):
                    batch = keys[start:start+400]
                    for row in db.execute("SELECT identity,photos_json FROM parts_visual_gallery WHERE expires_at>%s AND identity IN ("+",".join("%s" for _ in batch)+")",(int(time.time()),*batch)):
                        photos=json.loads(row["photos_json"])
                        if isinstance(photos,list):
                            galleries[row["identity"]]=photos
        except Exception:
            log.debug("Visual gallery table unavailable")
        result=[]
        for item,key in zip(items,keys):
            view=_present_photos(item,galleries.get(key,[]))
            user_photos=manual.get(item.get("id"),[])
            seen={p["image_url"] for p in user_photos}
            view["photos"]=user_photos+[p for p in view["photos"] if p["image_url"] not in seen]
            result.append(view)
        return result

    def present(self,item):
        return self.present_many([item])[0] if item else item

    def read_asset(self,digest):
        if not re.fullmatch(r"[a-f0-9]{64}",digest) or not attachment_bucket.enabled():
            return None
        try:
            with self.catalog.read_conn() as db:
                row = db.execute("SELECT size,source_url FROM parts_visual_assets WHERE digest=%s", (digest,)).fetchone()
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
