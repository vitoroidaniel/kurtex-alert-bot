"""Bounded, owner-scoped inputs for native generation.

Only previously authorized chat attachments are eligible. Never resolve a
client-supplied blob ID or URL. Supplied action text is untrusted evidence.
"""
import base64
import hashlib
import json
import re

MAX_IMAGES=8
MAX_IMAGE_BYTES=3*1024*1024
MAX_TOTAL_IMAGE_BYTES=8*1024*1024

def request_context(data):
    result={}
    for key,limit in (("attachment_ids",8),("knowledge_ids",12)):
        value=data.get(key,[])
        if not isinstance(value,list) or len(value)>limit or any(not isinstance(v,str) or not 1<=len(v)<=80 for v in value):
            raise ValueError("Invalid "+key)
        result[key]=list(dict.fromkeys(value))
    for key,limit in (("action_context",12000),("board_context",12000)):
        value=data.get(key) or ""
        if not isinstance(value,str) or len(value)>limit:raise ValueError("Invalid "+key)
        result[key]=value
    for key in ("web_search","similar_cases"):
        value=data.get(key,False if key=="web_search" else True)
        if type(value) is not bool:raise ValueError("Invalid "+key)
        result[key]=value
    return result

def fingerprint(message,context):
    return hashlib.sha256(json.dumps({"message":message,"context":context},sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()

def selected_attachments(chat,ids):
    owned={str(a.get("id")):a for a in chat.get("attachments",[]) if isinstance(a,dict) and a.get("id")}
    if any(i not in owned for i in ids):raise LookupError("Attachment not found in this chat")
    return [owned[i] for i in ids]

def attachment_context(store,attachments):
    evidence=[];images=[];total=0
    def image(item):
        nonlocal total
        if len(images)>=MAX_IMAGES:raise ValueError("Too many image frames selected")
        digest=item.get("blob")
        if not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest):raise ValueError("Stored image is unavailable")
        raw=store.read_blob(digest)
        mime=item.get("mime")
        valid=(mime=="image/jpeg" and raw.startswith(b"\xff\xd8\xff")) or (mime=="image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or (mime=="image/webp" and raw[:4]==b"RIFF" and raw[8:12]==b"WEBP")
        if not valid or len(raw)>MAX_IMAGE_BYTES or total+len(raw)>MAX_TOTAL_IMAGE_BYTES:raise ValueError("Invalid or oversized image evidence")
        total+=len(raw)
        images.append("data:"+mime+";base64,"+base64.b64encode(raw).decode("ascii"))
    for item in attachments:
        entry={"kind":"user attachment","name":str(item.get("name",""))[:120],"attachment_type":item.get("kind")}
        kind=item.get("kind")
        if kind=="document":entry["content"]=str(item.get("content",""))[:6000]
        elif kind=="image":
            image(item);entry["image_index"]=len(images)
        elif kind=="audio":
            entry["transcript"]=str(item.get("transcript",""))[:6000]
            entry["limitation"]="Speech transcript only; no acoustic diagnosis."
        elif kind=="video":
            frames=item.get("frames",[])
            if not frames:raise ValueError("Video frames unavailable")
            for frame in frames:image(frame)
            entry["frame_count"]=len(frames)
            entry["frame_timestamps"]=[str(frame.get("timestamp",""))[:30] for frame in frames]
            entry["transcript"]=str(item.get("transcript",""))[:6000]
            entry["limitation"]="Sampled frames and speech transcript only; not continuous video."
        else:raise ValueError("Unsupported attachment type")
        evidence.append(entry)
    return evidence,images
