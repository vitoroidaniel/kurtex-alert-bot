"""PostgreSQL manual photo metadata and bytes using the catalog transaction."""
import hashlib
import uuid
from urllib.parse import urlsplit
from backend.storage.parts_manual_photos import normalize,MAX_UPLOAD,MAX_PHOTOS

class PostgresPartsPhotos:
    MAX_UPLOAD=MAX_UPLOAD

    def __init__(self,catalog):
        self.catalog=catalog

    def add(self,part_id,actor_id,*,raw=None,url=""):

        data=None
        if raw is not None:
            data=normalize(raw)
            digest=hashlib.sha256(data).hexdigest()
            url=""
        else:
            from backend.ai.parts_visual_search import prepare_image
            url=str(url or "").strip()
            if not url or len(url)>2048 or urlsplit(url).scheme!="https":
                raise ValueError("Enter a public HTTPS image URL")
            try:
                jpeg,digest,_,_=prepare_image(url)
            except Exception as exc:
                raise ValueError("Image URL could not be loaded. Try uploading the image instead.") from exc
        with self.catalog.write_tx() as db:

            if not db.execute("SELECT 1 FROM parts_manual_items WHERE id=%s",(part_id,)).fetchone():
                raise ValueError("Part not found")
            if db.execute("SELECT 1 FROM parts_manual_photos WHERE part_id=%s AND digest=%s",(part_id,digest)).fetchone():
                return False
            count=db.execute("SELECT COUNT(*) FROM parts_manual_photos WHERE part_id=%s",(part_id,)).fetchone()[0]
            if count>=MAX_PHOTOS:
                raise ValueError("Maximum 12 manual photos per part")
            pos=db.execute("SELECT COALESCE(MAX(position),-1)+1 FROM parts_manual_photos WHERE part_id=%s",(part_id,)).fetchone()[0]
            db.execute("INSERT INTO parts_manual_photos(id,part_id,position,data,url,digest,actor_id,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,to_char(clock_timestamp() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS'))",
                       (uuid.uuid4().hex,part_id,pos,data,url,digest,actor_id))
        return True

    def list_many(self,part_ids):
        if not part_ids:
            return {}
        result={}
        with self.catalog.read_conn() as db:

            for start in range(0,len(part_ids),400):
                batch=part_ids[start:start+400]
                for row in db.execute("SELECT id,part_id,url,position FROM parts_manual_photos WHERE part_id IN ("+",".join("%s" for _ in batch)+") ORDER BY position,id",batch):
                    url=row["url"] or "/api/parts-manual/manual-photos/"+row["id"]
                    result.setdefault(row["part_id"],[]).append(dict(manual_id=row["id"],image_url=url,thumbnail_url=url,source_url=row["url"],title="Manually added photo",source="Manual upload" if not row["url"] else "Manual image link",verification="manual"))
        return result

    def change(self,part_id,photo_id,action,*,actor_id=""):
        with self.catalog.write_tx() as db:

            rows=db.execute("SELECT id FROM parts_manual_photos WHERE part_id=%s ORDER BY position,id",(part_id,)).fetchall()
            ids=[r["id"] for r in rows]
            if photo_id not in ids:
                raise ValueError("Photo not found")
            i=ids.index(photo_id)
            if action=="delete":
                from backend.infrastructure.parts_recovery import archive
                archive(db,"photo",actor_id,part_id=part_id,photo_id=photo_id)
                db.execute("DELETE FROM parts_manual_photos WHERE part_id=%s AND id=%s",(part_id,photo_id))
                ids.pop(i)
            elif action=="cover":
                ids.insert(0,ids.pop(i))
            elif action=="earlier" and i>0:
                ids[i-1],ids[i]=ids[i],ids[i-1]
            elif action=="later" and i+1<len(ids):
                ids[i+1],ids[i]=ids[i],ids[i+1]
            elif action not in ("earlier","later"):
                raise ValueError("Unknown photo action")
            for pos,ident in enumerate(ids):
                db.execute("UPDATE parts_manual_photos SET position=%s WHERE part_id=%s AND id=%s",(pos,part_id,ident))

    def read(self,photo_id):
        with self.catalog.read_conn() as db:

            row=db.execute("SELECT p.data FROM parts_manual_photos p JOIN parts_manual_items i ON i.id=p.part_id WHERE p.id=%s",(photo_id,)).fetchone()
            return bytes(row["data"]) if row and row["data"] else None
