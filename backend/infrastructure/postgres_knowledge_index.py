"""Native PostgreSQL knowledge indexing, embedding enrichment and retrieval."""
import json
import math
import re
import time
from contextlib import contextmanager
from psycopg import sql
from backend.ai.knowledge_index import fingerprint,chunks,cloud_embeddings,MODEL
from backend.ai.maintenance_ai import tokens, COMPONENTS
from backend.infrastructure.postgres_fleet_sheets import indexed_row

class PostgresKnowledgeIndex:
    def __init__(self,pg,schema,embed=cloud_embeddings):
        if not re.fullmatch(r"kurtex_ai_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated AI schemas are supported")
        self.pg=pg
        self.schema=schema
        self.embed=embed

    @contextmanager
    def connect(self,read_only=False):
        with self.pg.transaction(read_only=read_only) as db:
            db.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
            if not read_only:db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":knowledge-index",))
            previous=db.row_factory
            db.row_factory=indexed_row
            try:
                yield db
            finally:
                db.row_factory=previous

    def sync(self,items):
        with self.connect() as db:
            self.sync_transaction(db,items)

    def sync_transaction(self,db,items):
        """Synchronize the derived index within the caller's transaction."""
        docs={str(x["id"]):x for x in items if x.get("id") and x.get("content")}
        db.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":knowledge-index",))
        old={r["id"]:r["signature"] for r in db.execute("SELECT id,signature FROM documents")}
        for ident in old.keys()-docs.keys():
            db.execute("DELETE FROM chunks WHERE doc=%s",(ident,))
            db.execute("DELETE FROM documents WHERE id=%s",(ident,))
        for ident,item in docs.items():
            sig=fingerprint(json.dumps([item.get("title"),item.get("content"),item.get("tags"),item.get("source")],ensure_ascii=False))
            if old.get(ident)==sig: continue
            db.execute("DELETE FROM chunks WHERE doc=%s",(ident,))
            db.execute("INSERT INTO documents VALUES (%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET signature=excluded.signature,title=excluded.title,source=excluded.source",(ident,sig,item.get("title",""),item.get("source","manual")))
            for n,(offset,content) in enumerate(chunks(item["content"])):
                terms=sorted(tokens(content+" "+str(item.get("title",""))+" "+" ".join(item.get("tags") or [])))
                db.execute("INSERT INTO chunks (doc,ordinal,\"offset\",content,terms,vector,model) VALUES (%s,%s,%s,%s,%s,%s,%s)",(ident,n,offset,content,json.dumps(terms),None,None))
    def enrich(self,limit=16):
        with self.connect() as db:
            rows=db.execute("SELECT doc,ordinal,content FROM chunks WHERE vector IS NULL OR model IS NULL OR model!=%s ORDER BY doc,ordinal LIMIT %s",(MODEL,limit)).fetchall()
        if not rows: return 0
        vectors=self.embed([r["content"] for r in rows])
        if not vectors:raise RuntimeError('Embedding provider unavailable')
        if len(vectors)!=len(rows) or any(not isinstance(v,list) or len(v)!=1024 or not all(type(x) in (int,float) and math.isfinite(x) for x in v) for v in vectors):
            raise ValueError('Invalid embedding response')
        with self.connect() as db:
            for row,vector in zip(rows,vectors):
                db.execute("UPDATE chunks SET vector=%s,model=%s WHERE doc=%s AND ordinal=%s AND content=%s",(json.dumps(vector),MODEL,row["doc"],row["ordinal"],row["content"]))
        return len(rows)
    def search(self,query,items,limit=5,sync=True):
        """sync=False when every change of the documents already updates the index in its own transaction."""
        if sync:self.sync(items)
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
                db.execute("INSERT INTO usage VALUES (%s,1,%s) ON CONFLICT(doc) DO UPDATE SET retrievals=usage.retrievals+1,last_retrieved=excluded.last_retrieved",(str(item["id"]),time.time()))
        return result
    def stats(self):
        with self.connect(read_only=True) as db:
            return {"documents":db.execute("SELECT count(*) FROM documents").fetchone()[0],
                    "chunks":db.execute("SELECT count(*) FROM chunks").fetchone()[0],
                    "embedded_chunks":db.execute("SELECT count(*) FROM chunks WHERE model=%s AND vector IS NOT NULL",(MODEL,)).fetchone()[0],
                    "usage":[dict(r) for r in db.execute("SELECT u.doc,d.title,u.retrievals,u.last_retrieved FROM usage u JOIN documents d ON d.id=u.doc ORDER BY u.retrievals DESC LIMIT 50")],
                    "model":MODEL}

