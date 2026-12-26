"""Bounded external providers. No mutable local media or SQLite fallback."""
import hashlib
import json
import mimetypes
import re
import secrets
from urllib.parse import quote, urlsplit
import requests
from backend.storage import attachment_bucket as bucket
from backend.storage.knowledge_files import NAME as KNOWLEDGE_KEY

MAX_MEDIA=20*1024*1024
SUPPORT_KEY=re.compile(r"[0-9a-f]{40}\.(?:png|jpg|webp|pdf)")
DIGEST=re.compile(r"[0-9a-f]{64}")

def bounded(response,limit):
    if response.status_code!=200:raise RuntimeError("Upstream unavailable")
    if int(response.headers.get("Content-Length") or 0)>limit:raise OverflowError("Response exceeds limit")
    chunks=[];size=0
    for chunk in response.iter_content(65536):
        size+=len(chunk)
        if size>limit:raise OverflowError("Response exceeds limit")
        chunks.append(chunk)
    return b"".join(chunks)

class TelegramProvider:
    def __init__(self,token,transport=requests):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}",token):raise ValueError("Invalid Telegram token")
        self._token=token;self._transport=transport
    def _call(self,method,params=None):
        if method not in ("getMe","getFile","getUserProfilePhotos"):raise ValueError("Unsupported method")
        try:
            with self._transport.get("https://api.telegram.org/bot"+self._token+"/"+method,params=params or {},timeout=(4,10),stream=True,allow_redirects=False) as response:
                if response.status_code in (400,404):raise LookupError("Telegram object unavailable")
                value=json.loads(bounded(response,1024*1024))
            if value.get("ok") is not True:raise LookupError("Telegram object unavailable")
            return value["result"]
        except (LookupError,OverflowError):raise
        except Exception:raise RuntimeError("Telegram request failed") from None
    def get_me(self):return self._call("getMe")
    def download(self,fid):
        if not isinstance(fid,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}",fid):raise LookupError("Invalid file reference")
        item=self._call("getFile",{"file_id":fid})
        if int(item.get("file_size") or 0)>MAX_MEDIA:raise OverflowError("Telegram file exceeds limit")
        path=item.get("file_path","")
        if not re.fullmatch(r"[A-Za-z0-9_./-]{1,512}",path) or any(x in ("",".","..") for x in path.split("/")):raise LookupError("Invalid Telegram path")
        name=path.rsplit("/",1)[-1]
        try:
            with self._transport.get("https://api.telegram.org/file/bot"+self._token+"/"+quote(path,safe="/"),timeout=(4,20),stream=True,allow_redirects=False) as response:
                if response.status_code in (400,404):raise LookupError("Telegram media unavailable")
                raw=bounded(response,MAX_MEDIA)
        except (LookupError,OverflowError):raise
        except Exception:raise RuntimeError("Telegram media unavailable") from None
        return raw,mimetypes.guess_type(name)[0] or "application/octet-stream",name
    def avatar(self,uid):
        data=self._call("getUserProfilePhotos",{"user_id":int(uid),"limit":1})
        photos=data.get("photos") or []
        if not photos or not photos[0]:raise LookupError("No avatar")
        return self.download(photos[0][0]["file_id"])

class ObjectStore:
    def __init__(self,client=None,name=None):
        self.client=client if client is not None else bucket.client()
        self.name=name if name is not None else bucket.bucket()
    def read(self,key,limit):
        try:obj=self.client.get_object(Bucket=self.name,Key=key)
        except Exception as exc:
            if getattr(exc,"response",{}).get("Error",{}).get("Code") in ("NoSuchKey","404","NotFound"):raise FileNotFoundError("Object not found") from None
            raise RuntimeError("Object storage read failed") from None
        body=obj["Body"]
        try:
            if obj.get("ContentLength",0)>limit:raise OverflowError("Object too large")
            raw=body.read(limit+1)
            if len(raw)>limit:raise OverflowError("Object too large")
            sha=obj.get("Metadata",{}).get("sha256")
            if not sha or hashlib.sha256(raw).hexdigest()!=sha:raise IOError("Object checksum mismatch")
            return raw
        finally:body.close()
    def put(self,key,raw,mime):
        sha=hashlib.sha256(raw).hexdigest()
        self.client.put_object(Bucket=self.name,Key=key,Body=raw,ContentType=mime,Metadata={"sha256":sha})
        if self.read(key,len(raw))!=raw:raise IOError("Object readback mismatch")
    def ready(self):
        self.client.head_bucket(Bucket=self.name)
        return True

class ChatMedia:
    def __init__(self,store):self.store=store
    def put_blob(self,raw):
        if not isinstance(raw,bytes) or len(raw)>80*1024*1024:raise OverflowError("Chat media too large")
        digest=hashlib.sha256(raw).hexdigest()
        self.store.put("ai-media/v1/"+digest,raw,"application/octet-stream")
        return digest
    def read_blob(self,digest):
        if not isinstance(digest,str) or not DIGEST.fullmatch(digest):raise ValueError("Invalid digest")
        raw=self.store.read("ai-media/v1/"+digest,80*1024*1024)
        if hashlib.sha256(raw).hexdigest()!=digest:raise IOError("Chat media checksum mismatch")
        return raw

class SupportFiles:
    def __init__(self,store):self.store=store
    def read(self,key,limit):
        if not SUPPORT_KEY.fullmatch(key):raise ValueError("Invalid file key")
        return self.store.read("support/v1/"+key,min(limit,10*1024*1024))
    def put(self,raw,mime):
        extensions={"image/png":".png","image/jpeg":".jpg","image/webp":".webp","application/pdf":".pdf"}
        if mime not in extensions or not isinstance(raw,bytes) or len(raw)>10*1024*1024:raise ValueError("Invalid support file")
        key=secrets.token_hex(20)+extensions[mime]
        self.store.put("support/v1/"+key,raw,mime)
        return key

class KnowledgeFiles:
    """Originals of knowledge documents. Replaced originals stay in the bucket: nothing links to them anymore."""
    def __init__(self,store):self.store=store
    def read(self,item):
        name=str((item or {}).get("file") or "")
        if not KNOWLEDGE_KEY.fullmatch(name):return None
        try:raw=self.store.read("knowledge/v1/"+name,10*1024*1024)
        except FileNotFoundError:return None
        return raw,"."+name.rpartition(".")[2]
    def keep(self,item,raw,ext):
        name=str(item["id"])+ext
        if not KNOWLEDGE_KEY.fullmatch(name) or not isinstance(raw,bytes) or len(raw)>10*1024*1024:raise ValueError("Invalid knowledge file")
        try:self.store.put("knowledge/v1/"+name,raw,"application/octet-stream")
        except Exception as exc:raise OSError("Knowledge file was not stored") from exc
        item["file"],item["file_size"]=name,len(raw)
    def drop(self,item):pass

def private_bot_health(url):
    p=urlsplit(url)
    if p.scheme!="http" or not p.hostname or not p.hostname.endswith(".railway.internal") or p.username or p.password or p.query or p.fragment or p.path not in ("","/"):
        raise ValueError("Private Telegram health origin required")
    try:
        with requests.get(url.rstrip("/")+"/health/ready",timeout=(2,3),stream=True,allow_redirects=False) as r:
            data=json.loads(bounded(r,16384))
        return {"alive":data.get("ready") is True,"polling_running":data.get("ready") is True}
    except Exception:return {"alive":False,"polling_running":False}
