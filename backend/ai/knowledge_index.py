"""Persistent hybrid knowledge retrieval. Documents remain the source of truth."""
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import urllib.request
from backend.ai.maintenance_ai import tokens, COMPONENTS

MODEL = "@cf/baai/bge-m3"

def fingerprint(text):
    return hashlib.sha256(" ".join(str(text).casefold().split()).encode()).hexdigest()

def chunks(text, size=1400, overlap=220):
    text=str(text or "")
    start=0
    while start<len(text):
        end=min(len(text),start+size)
        if end<len(text):
            cut=text.rfind("\n",start+size//2,end)
            if cut>start: end=cut
        value=text[start:end].strip()
        if value: yield start,value
        if end==len(text): break
        start=max(start+1,end-overlap)

def cloud_embeddings(texts):
    account=os.getenv("CLOUDFLARE_ACCOUNT_ID","").strip()
    token=os.getenv("CLOUDFLARE_API_TOKEN","").strip()
    if not account or not token: return None
    request=urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{MODEL}",
        data=json.dumps({"text":texts}).encode(),
        headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urllib.request.urlopen(request,timeout=8) as response:
        data=json.load(response).get("result",{}).get("data")
    if not isinstance(data,list) or len(data)!=len(texts): raise ValueError("Invalid embedding response")
    vectors=[]
    for vector in data:
        if len(vector)!=1024 or not all(math.isfinite(float(v)) for v in vector): raise ValueError("Invalid embedding vector")
        norm=math.sqrt(sum(v*v for v in vector))
        if not norm: raise ValueError("Empty embedding")
        vectors.append([v/norm for v in vector])
    return vectors

class KnowledgeIndex:
    def __init__(self,path,embed=cloud_embeddings):
        self.path=path; self.embed=embed
        with self.connect() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY, signature TEXT NOT NULL, title TEXT, source TEXT);
              CREATE TABLE IF NOT EXISTS chunks(doc TEXT, ordinal INTEGER, offset INTEGER, content TEXT, terms TEXT, vector TEXT, model TEXT, PRIMARY KEY(doc,ordinal));
              CREATE TABLE IF NOT EXISTS usage(doc TEXT PRIMARY KEY, retrievals INTEGER DEFAULT 0, last_retrieved REAL);
            """)
    def connect(self):
        db=sqlite3.connect(self.path,timeout=10); db.row_factory=sqlite3.Row; return db
    def sync(self,items):
        docs={str(x["id"]):x for x in items if x.get("id") and x.get("content")}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old={r["id"]:r["signature"] for r in db.execute("SELECT id,signature FROM documents")}
            for ident in old.keys()-docs.keys():
                db.execute("DELETE FROM chunks WHERE doc=?",(ident,))
                db.execute("DELETE FROM documents WHERE id=?",(ident,))
            for ident,item in docs.items():
                sig=fingerprint(json.dumps([item.get("title"),item.get("content"),item.get("tags"),item.get("source")],ensure_ascii=False))
                if old.get(ident)==sig: continue
                db.execute("DELETE FROM chunks WHERE doc=?",(ident,))
                db.execute("INSERT OR REPLACE INTO documents VALUES (?,?,?,?)",(ident,sig,item.get("title",""),item.get("source","manual")))
                for n,(offset,content) in enumerate(chunks(item["content"])):
                    terms=sorted(tokens(content+" "+str(item.get("title",""))+" "+" ".join(item.get("tags") or [])))
                    db.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?,?)",(ident,n,offset,content,json.dumps(terms),None,None))
    def enrich(self,limit=16):
        with self.connect() as db:
            rows=db.execute("SELECT doc,ordinal,content FROM chunks WHERE vector IS NULL OR model IS NULL OR model!=? ORDER BY doc,ordinal LIMIT ?",(MODEL,limit)).fetchall()
        if not rows: return 0
        vectors=self.embed([r["content"] for r in rows])
        if not vectors:return 0
        with self.connect() as db:
            for row,vector in zip(rows,vectors):
                db.execute("UPDATE chunks SET vector=?,model=? WHERE doc=? AND ordinal=? AND content=?",(json.dumps(vector),MODEL,row["doc"],row["ordinal"],row["content"]))
        return len(rows)
    def search(self,query,items,limit=5):
        self.sync(items)
        wanted=tokens(query)
        if not wanted:return []
        try:
            self.enrich(16)
            vectors=self.embed([query[:4000]])
            qvector=vectors[0] if vectors else None
        except Exception:qvector=None
        codes={w for w in wanted if any(c.isdigit() for c in w)}
        byid={str(x["id"]):x for x in items if x.get("id")}
        ranked=[]
        with self.connect() as db:
            for row in db.execute("SELECT * FROM chunks"):
                if row["doc"] not in byid:continue
                terms=set(json.loads(row["terms"])); overlap=wanted&terms
                lexical=sum(4 if w in codes else 2 if w in COMPONENTS else 1 for w in overlap)
                semantic=0
                if qvector and row["vector"] and row["model"]==MODEL:
                    vector=json.loads(row["vector"])
                    if len(vector)==len(qvector):semantic=sum(a*b for a,b in zip(vector,qvector))
                if not overlap and semantic<.65:continue
                if codes and not codes&terms and semantic<.8:continue
                score=lexical+max(0,semantic)*4
                ranked.append((score,row))
        result=[]; seen=set()
        for score,row in sorted(ranked,key=lambda x:x[0],reverse=True):
            ident=row["doc"]
            if ident in seen:continue
            seen.add(ident)
            item=dict(byid[ident]);item["content"]=row["content"];item["chunk"]=row["ordinal"]+1;item["score"]=round(score,3)
            result.append(item)
            if len(result)>=limit:break
        with self.connect() as db:
            for item in result:
                db.execute("INSERT INTO usage VALUES (?,1,?) ON CONFLICT(doc) DO UPDATE SET retrievals=retrievals+1,last_retrieved=excluded.last_retrieved",(str(item["id"]),time.time()))
        return result
    def stats(self):
        with self.connect() as db:
            return {"documents":db.execute("SELECT count(*) FROM documents").fetchone()[0],
                    "chunks":db.execute("SELECT count(*) FROM chunks").fetchone()[0],
                    "embedded_chunks":db.execute("SELECT count(*) FROM chunks WHERE model=? AND vector IS NOT NULL",(MODEL,)).fetchone()[0],
                    "usage":[dict(r) for r in db.execute("SELECT u.doc,d.title,u.retrievals,u.last_retrieved FROM usage u JOIN documents d ON d.id=u.doc ORDER BY u.retrievals DESC LIMIT 50")],
                    "model":MODEL}

def possible_conflicts(items,limit=30):
    """Heuristic review flags, never automatic corrections."""
    results=[]
    for i,a in enumerate(items):
        at=tokens(a.get("title","")+" "+" ".join(a.get("tags") or []))
        for b in items[i+1:]:
            bt=tokens(b.get("title","")+" "+" ".join(b.get("tags") or []))
            if len(at&bt)<2 or len(at&bt)/max(1,len(at|bt))<.55:continue
            ac=str(a.get("content",""));bc=str(b.get("content",""))
            if fingerprint(ac)==fingerprint(bc):kind="duplicate"
            else:
                neg=r"\b(?:never|do not|must not|prohibited|not recommended)\b"
                if bool(re.search(neg,ac,re.I))==bool(re.search(neg,bc,re.I)):continue
                kind="possible_conflict"
            results.append({"first":a.get("id"),"second":b.get("id"),"kind":kind})
            if len(results)>=limit:return results
    return results
