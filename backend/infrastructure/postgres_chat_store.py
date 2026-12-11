"""Native PostgreSQL chat state with revision fencing and injected media storage.

The media backend is required and must provide put_blob/read_blob. No local
file fallback, schema creation, or legacy JSON import occurs in this class.
"""
import base64
import copy
import hashlib
import json
import re

from psycopg import sql
from backend.ai.ai_chat_store import ChatConflict


class PostgresChatStore:
    def __init__(self,pg,schema,media):
        if not re.fullmatch(r"kurtex_ai_[a-f0-9]{32}",schema):
            raise ValueError("Verified isolated AI schema required")
        self.pg=pg
        self.table=sql.Identifier(schema,"chat_users")
        self.media=media

    def put_blob(self,raw):
        digest=hashlib.sha256(raw).hexdigest()
        if self.media.put_blob(raw)!=digest:
            raise ValueError("Media checksum mismatch")
        return digest

    def read_blob(self,digest):
        if not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest):
            raise ValueError("Invalid media reference")
        raw=self.media.read_blob(digest)
        if hashlib.sha256(raw).hexdigest()!=digest:
            raise ValueError("Stored media checksum mismatch")
        return raw

    def externalize(self,chats):
        chats=copy.deepcopy(chats)
        for chat in chats:
            for item in chat.get("attachments",[]):
                for media in [item]+item.get("frames",[]):
                    inline_data=media.pop("data",None)
                    inline_raw=media.pop("raw_b64",None)
                    value=inline_data or inline_raw
                    if value:
                        media["blob"]=self.put_blob(base64.b64decode(value.split(",",1)[-1],validate=True))
        return chats

    @staticmethod
    def _revision(row):
        return hashlib.sha256(row["chats"].encode("utf-8")).hexdigest() if row else "missing"

    def all_chats(self):
        with self.pg.transaction(read_only=True) as conn:
            rows=conn.execute(sql.SQL("SELECT id,chats FROM {} ORDER BY id").format(self.table)).fetchall()
        for row in rows:
            yield row["id"],json.loads(row["chats"])

    def read_versioned(self,key):
        with self.pg.transaction(read_only=True) as conn:
            row=conn.execute(sql.SQL("SELECT chats FROM {} WHERE id=%s").format(self.table),(str(key),)).fetchone()
        return (json.loads(row["chats"]) if row else [],self._revision(row))

    def read(self,key):
        return self.read_versioned(key)[0]

    def save(self,key,chats,*,expected_revision=None):
        key=str(key)
        if not key or len(key)>160 or not isinstance(chats,list):
            raise ValueError("Invalid chat owner or history")
        if expected_revision is None:
            raise ChatConflict("A current chat revision is required.")
        content=json.dumps(self.externalize(chats),ensure_ascii=False,separators=(",",":"),allow_nan=False)
        with self.pg.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("chat:"+key,))
            row=conn.execute(sql.SQL("SELECT chats FROM {} WHERE id=%s FOR UPDATE").format(self.table),(key,)).fetchone()
            if self._revision(row)!=expected_revision:
                raise ChatConflict("Chat changed in another session. Reload and retry.")
            conn.execute(sql.SQL("INSERT INTO {} (id,chats) VALUES(%s,%s) ON CONFLICT(id) DO UPDATE SET chats=excluded.chats")
                         .format(self.table),(key,content))
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    def hydrate(self,item):
        item=dict(item)
        if item.get("kind")=="video":
            item["frames"]=[self.hydrate(f) for f in item.get("frames",[])]
            return item
        if item.get("blob"):
            raw=base64.b64encode(self.read_blob(item["blob"])).decode("ascii")
            if item.get("kind")=="image":
                item["data"]="data:"+item["mime"]+";base64,"+raw
            else:
                item["raw_b64"]=raw
        return item
