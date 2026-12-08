"""User-supplied gallery images, independent of automatic image verification."""
import hashlib
import io
import logging
import uuid
from urllib.parse import urlsplit

from backend.storage.db import read_conn, write_tx
from backend.storage import parts_manual_store as parts

MAX_UPLOAD = 8 * 1024 * 1024
MAX_SAVED = 1024 * 1024
MAX_PHOTOS = 12

def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS parts_manual_photos (
        id TEXT PRIMARY KEY, part_id TEXT NOT NULL, position INTEGER NOT NULL,
        data BLOB, url TEXT NOT NULL DEFAULT '', digest TEXT NOT NULL,
        actor_id TEXT NOT NULL DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(part_id) REFERENCES parts_manual_items(id) ON DELETE CASCADE,
        UNIQUE(part_id,digest))""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_parts_manual_photos_part ON parts_manual_photos(part_id,position)")

def normalize(raw):
    from PIL import Image, ImageOps
    if not 0 < len(raw) <= MAX_UPLOAD:
        raise ValueError("Image must be at most 8 MB")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.format not in ("JPEG","PNG","WEBP") or im.width*im.height>24_000_000 or min(im.size)<40 or getattr(im,"n_frames",1)!=1:
                raise ValueError("Use a valid JPEG, PNG or WebP image")
            im=ImageOps.exif_transpose(im).convert("RGBA")
            im.thumbnail((1400,1400))
            white=Image.new("RGB",im.size,"white")
            white.paste(im,mask=im.getchannel("A"))
            for quality in (86,75,60,45):
                out=io.BytesIO()
                white.save(out,format="JPEG",quality=quality,optimize=True)
                data=out.getvalue()
                if len(data)<=MAX_SAVED:
                    return data
    except (OSError,Image.DecompressionBombError) as exc:
        raise ValueError("Invalid or unsupported image") from exc
    raise ValueError("Image could not be compressed")

def add(part_id,actor_id,*,raw=None,url=""):
    parts.init()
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
    with write_tx() as db:
        schema(db)
        if not db.execute("SELECT 1 FROM parts_manual_items WHERE id=?",(part_id,)).fetchone():
            raise ValueError("Part not found")
        if db.execute("SELECT 1 FROM parts_manual_photos WHERE part_id=? AND digest=?",(part_id,digest)).fetchone():
            return False
        count=db.execute("SELECT COUNT(*) FROM parts_manual_photos WHERE part_id=?",(part_id,)).fetchone()[0]
        if count>=MAX_PHOTOS:
            raise ValueError("Maximum 12 manual photos per part")
        pos=db.execute("SELECT COALESCE(MAX(position),-1)+1 FROM parts_manual_photos WHERE part_id=?",(part_id,)).fetchone()[0]
        db.execute("INSERT INTO parts_manual_photos(id,part_id,position,data,url,digest,actor_id) VALUES(?,?,?,?,?,?,?)",
                   (uuid.uuid4().hex,part_id,pos,data,url,digest,actor_id))
    return True

def list_many(part_ids):
    if not part_ids:
        return {}
    result={}
    with read_conn() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_manual_photos'").fetchone():
            return result
        for start in range(0,len(part_ids),400):
            batch=part_ids[start:start+400]
            for row in db.execute("SELECT id,part_id,url,position FROM parts_manual_photos WHERE part_id IN ("+",".join("?" for _ in batch)+") ORDER BY position,id",batch):
                url=row["url"] or "/api/parts-manual/manual-photos/"+row["id"]
                result.setdefault(row["part_id"],[]).append(dict(manual_id=row["id"],image_url=url,thumbnail_url=url,source_url=row["url"],title="Manually added photo",source="Manual upload" if not row["url"] else "Manual image link",verification="manual"))
    return result

def change(part_id,photo_id,action):
    with write_tx() as db:
        schema(db)
        rows=db.execute("SELECT id FROM parts_manual_photos WHERE part_id=? ORDER BY position,id",(part_id,)).fetchall()
        ids=[r["id"] for r in rows]
        if photo_id not in ids:
            raise ValueError("Photo not found")
        i=ids.index(photo_id)
        if action=="delete":
            db.execute("DELETE FROM parts_manual_photos WHERE part_id=? AND id=?",(part_id,photo_id))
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
            db.execute("UPDATE parts_manual_photos SET position=? WHERE part_id=? AND id=?",(pos,part_id,ident))

def read(photo_id):
    with read_conn() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts_manual_photos'").fetchone():
            return None
        row=db.execute("SELECT p.data FROM parts_manual_photos p JOIN parts_manual_items i ON i.id=p.part_id WHERE p.id=?",(photo_id,)).fetchone()
        return bytes(row["data"]) if row and row["data"] else None
