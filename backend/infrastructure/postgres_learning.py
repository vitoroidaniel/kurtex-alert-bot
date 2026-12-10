"""Auditable learning candidates. Only reviewed summaries enter shared retrieval."""
import hashlib
import json
import uuid
from datetime import datetime, timezone
from backend.ai.maintenance_ai import tokens, knowledge_excerpt

from contextlib import contextmanager
import re
from psycopg import sql
from backend.infrastructure.postgres_fleet_sheets import indexed_row


class PostgresLearningStore:
    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_ai_[a-f0-9]{32}",schema):
            raise ValueError("Only isolated AI schemas are supported")
        self.pg=pg
        self.schema=schema

    @contextmanager
    def connect(self):
        with self.pg.transaction() as db:
            db.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.schema)))
            # Match SQLite's original writer serialization across instances,
            # preventing review/recapture or ingest/deletion races.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":LearningStore",))
            previous=db.row_factory
            db.row_factory=indexed_row
            try:
                yield db
            finally:
                db.row_factory=previous

    def capture(self,source_key,source_type,title,evidence):
        evidence=str(evidence)[:40000];digest=hashlib.sha256(evidence.encode()).hexdigest()
        now=datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            old=db.execute('SELECT id,fingerprint FROM lessons WHERE source_key=%s',(source_key,)).fetchone()
            if old and old['fingerprint']==digest:return old['id']
            ident=old['id'] if old else uuid.uuid4().hex
            if old:
                db.execute("UPDATE lessons SET title=%s,evidence=%s,fingerprint=%s,status='pending',content='',tags='[]',reviewer=NULL,updated_at=%s WHERE id=%s",(title[:160],evidence,digest,now,ident))
            else:
                db.execute('INSERT INTO lessons (id,source_key,source_type,title,evidence,fingerprint,status,created_at,updated_at,content,tags) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'','[]')',(ident,source_key,source_type,title[:160],evidence,digest,'pending',now,now))
            return ident
    def capture_chat(self,owner,chat,latest_only=False):
        messages=chat.get('messages') or []
        pairs=[]
        for index,message in enumerate(messages):
            if message.get('role')!='assistant':continue
            previous=messages[index-1] if index else {}
            key=message.get('id') or message.get('at') or str(index)
            evidence='Agent report (unverified):\n'+str(previous.get('content',''))+'\n\nAI suggestion (NOT confirmed):\n'+str(message.get('content',''))
            pairs.append((f'chat:{owner}:{chat["id"]}:{key}', evidence))
        if latest_only and pairs:
            pairs=pairs[-1:]
        for source_key,evidence in pairs:
            self.capture(source_key,'chat',chat.get('title') or 'Maintenance conversation',evidence)
    def capture_cases(self,cases):
        count=0
        for case in cases:
            ident=case.get('id') or case.get('full_id')
            if not ident:continue
            fields={key:case.get(key) for key in ('vehicle_type','unit_number','issue_text','description','notes','status','resolution','solution','close_notes','closing_notes','resolution_notes','closed_at','parts_replaced','replaced_parts','replaced_part_numbers') if case.get(key)}
            self.capture('case:'+str(ident),'case','Case '+str(ident),json.dumps(fields,ensure_ascii=False));count+=1
        return count
    def list(self,status='pending',offset=0):
        with self.connect() as db:
            total=db.execute('SELECT count(*) FROM lessons WHERE status=%s',(status,)).fetchone()[0]
            items=[dict(row) for row in db.execute('SELECT * FROM lessons WHERE status=%s ORDER BY updated_at DESC LIMIT 20 OFFSET %s',(status,offset))]
            counts={row[0]:row[1] for row in db.execute('SELECT status,count(*) FROM lessons GROUP BY status')}
        return {'items':items,'total':total,'counts':counts,'offset':offset}
    def feedback_list(self,kind="all",status="all",offset=0):
        classification="CASE WHEN source_key LIKE 'rating:%%' AND evidence LIKE '%%Agent rating: up (not verified technical evidence)' THEN 'positive' WHEN source_key LIKE 'rating:%%' THEN 'negative' ELSE 'report' END"
        base="source_type='agent_report'"
        where=base
        args=[]
        if kind!="all":
            where+=" AND ("+classification+")=%s";args.append(kind)
        if status!="all":
            where+=" AND status=%s";args.append(status)
        with self.connect() as db:
            counts={r[0]:r[1] for r in db.execute("SELECT "+classification+",count(*) FROM lessons WHERE "+base+" GROUP BY 1")}
            total=db.execute("SELECT count(*) FROM lessons WHERE "+where,args).fetchone()[0]
            pending=db.execute("SELECT count(*) FROM lessons WHERE "+base+" AND status='pending'").fetchone()[0]
            items=[dict(r) for r in db.execute("SELECT id,title,evidence,status,content,tags,reviewer,created_at,updated_at,source_key,("+classification+") AS kind FROM lessons WHERE "+where+" ORDER BY updated_at DESC LIMIT 20 OFFSET %s",args+[offset])]
        return {"items":items,"counts":counts,"total":total,"pending":pending,"offset":offset}
    def review(self,ident,status,content,title,tags,reviewer):
        if status not in ('approved','rejected','pending'):raise ValueError('Invalid review action')
        if status=='approved' and len(content.strip())<30:raise ValueError('Add a verified maintenance lesson with supporting evidence before approving.')
        now=datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            cursor=db.execute('UPDATE lessons SET status=%s,content=%s,title=%s,tags=%s,reviewer=%s,updated_at=%s WHERE id=%s',(status,content[:12000],title[:160],json.dumps(tags[:12]),reviewer,now,ident))
            return cursor.rowcount>0
    def matches(self,query,limit=5):
        wanted=tokens(query)
        if not wanted:return []
        with self.connect() as db:
            rows=db.execute("SELECT id,title,content,tags,source_type,updated_at FROM lessons WHERE status='approved'").fetchall()
        ranked=[]
        for row in rows:
            item=dict(row);item['tags']=json.loads(item['tags']);score=len(wanted & tokens(item['title']+' '+item['content']+' '+' '.join(item['tags'])))
            if score:
                item['content']=knowledge_excerpt(item['content'],query,2200);ranked.append((score,item))
        return [item for _,item in sorted(ranked,key=lambda pair:-pair[0])[:limit]]
