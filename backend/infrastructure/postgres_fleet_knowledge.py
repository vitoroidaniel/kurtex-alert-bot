"""Automatic fleet-experience index built from resolved/reported case records.

Fleet evidence is retrieval context, not manually approved repair guidance.  It is
kept separate from developer-reviewed AI feedback/lessons.
"""
import hashlib, json
from datetime import datetime, timezone
from backend.ai.maintenance_ai import tokens, knowledge_excerpt

USEFUL_FIELDS=(
 'id','vehicle_type','unit_number','report_driver','driver_name','group_name','issue_text',
 'description','notes','status','resolution','solution','close_notes','closing_notes',
 'resolution_notes','comments','load_type','location','priority','pickup','delivery',
 'setpoint','current_temp','temp_recorder','report_text','report_data','media','opened_at',
 'assigned_at','closed_at','agent_name','closed_by_name','resolution_secs','response_secs',
 'parts_replaced','replaced_parts','replaced_part_numbers','parts_recorded_at'
)

from contextlib import contextmanager
import re
from psycopg import sql
from backend.infrastructure.postgres_fleet_sheets import indexed_row


class PostgresFleetKnowledgeStore:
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
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(self.schema+":FleetKnowledgeStore",))
            previous=db.row_factory
            db.row_factory=indexed_row
            try:
                yield db
            finally:
                db.row_factory=previous

    def _record(self,case):
        data={k:case.get(k) for k in USEFUL_FIELDS if case.get(k) not in (None,'',[],{})}
        # Preserve additional scalar/report fields so future report questions are searchable.
        for k,v in case.items():
            if k not in data and isinstance(v,(str,int,float,bool)) and v not in ('',None):data[k]=v
        return data
    def ingest_cases(self,cases):
        with self.connect() as db:
            return self.ingest_transaction(db,cases)

    def ingest_transaction(self,db,cases):
        """Caller holds the index lock and sets the AI schema search path."""
        changed=0; skipped=0; now=datetime.now(timezone.utc).isoformat()
        for case in cases:
            cid=str(case.get('id') or case.get('full_id') or '').strip()
            if not cid:skipped+=1;continue
            if db.execute('SELECT 1 FROM deleted_case_ids WHERE case_id=%s',(cid,)).fetchone():
                skipped+=1;continue
            data=self._record(case); payload=json.dumps(data,ensure_ascii=False,sort_keys=True,default=str)
            fp=hashlib.sha256(payload.encode()).hexdigest()
            existing=db.execute('SELECT fingerprint FROM fleet_cases WHERE case_id=%s',(cid,)).fetchone()
            if existing and existing['fingerprint']==fp:continue
            resolved=bool(case.get('closed_at') or str(case.get('status','')).lower()=='done')
            detail=' '.join(str(data.get(k,'')) for k in ('issue_text','description','notes','comments','resolution','solution','close_notes','resolution_notes'))
            quality='resolved' if resolved else ('reported' if len(detail.strip())>=20 else 'incomplete')
            searchable=' '.join(str(v) for v in data.values() if isinstance(v,(str,int,float,bool)))
            searchable+=' '+' '.join(str(v) for v in (data.get('replaced_parts') or []))
            db.execute('''INSERT INTO fleet_cases(case_id,fingerprint,status,searchable,payload,quality,updated_at)
              VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(case_id) DO UPDATE SET fingerprint=excluded.fingerprint,
              status=excluded.status,searchable=excluded.searchable,payload=excluded.payload,
              quality=excluded.quality,updated_at=excluded.updated_at''',
              (cid,fp,str(case.get('status') or ''),searchable,payload,quality,now));changed+=1
        return {'changed':changed,'skipped':skipped}
    def delete_case(self,case_id):
        """Purge evidence and prevent an in-flight older snapshot from restoring it."""
        with self.connect() as db:
            db.execute('INSERT INTO deleted_case_ids(case_id) VALUES(%s) ON CONFLICT(case_id) DO NOTHING',(str(case_id),))
            db.execute('DELETE FROM fleet_cases WHERE case_id=%s',(str(case_id),))
    def stats(self):
        with self.connect() as db:
            total=db.execute('SELECT count(*) FROM fleet_cases').fetchone()[0]
            q={r[0]:r[1] for r in db.execute('SELECT quality,count(*) FROM fleet_cases GROUP BY quality')}
            last=db.execute('SELECT max(updated_at) FROM fleet_cases').fetchone()[0]
        return {'total':total,'resolved':q.get('resolved',0),'reported':q.get('reported',0),'incomplete':q.get('incomplete',0),'last_sync':last}
    def matches(self,query,limit=6):
        wanted=tokens(query)
        if not wanted:return []
        sample_terms=sorted(wanted,key=len,reverse=True)[:6]
        where_clause=' OR '.join(['LOWER(searchable) LIKE %s']*len(sample_terms))
        params=[f'%{t.lower()}%' for t in sample_terms]
        with self.connect() as db:
            rows=db.execute(
                f'SELECT case_id,payload,quality,searchable FROM fleet_cases WHERE ({where_clause}) ORDER BY updated_at DESC LIMIT 200',
                params,
            ).fetchall()
        ranked=[]
        for row in rows:
            s_low=(row['searchable'] or '').lower()
            score=sum(2 if w in s_low else 0 for w in wanted)
            if not score:continue
            score=len(wanted & tokens(s_low)) or score
            data=json.loads(row['payload']); data['case_id']=row['case_id'];data['evidence_quality']=row['quality']
            # keep prompt payload bounded
            for k,v in list(data.items()):
                if isinstance(v,str) and len(v)>1800:data[k]=knowledge_excerpt(v,query,1800)
            ranked.append((score,1 if row['quality']=='resolved' else 0,data))
        return [x[2] for x in sorted(ranked,key=lambda x:(-x[0],-x[1]))[:limit]]
