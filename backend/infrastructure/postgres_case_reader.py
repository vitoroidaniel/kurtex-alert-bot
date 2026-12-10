"""Read repository for PostgreSQL case-domain rehearsal tables.

Not wired into production Flask routes. It returns the same canonical JSON as
SQLite; writes and authorization remain in the current application until parity.
"""
import json
import re
from psycopg import sql

class PostgresCaseReader:
    def __init__(self,pg,schema):
        if not re.fullmatch(r"kurtex_domain_[a-f0-9]{32}",schema):
            raise ValueError("Only verified rehearsal schemas are supported")
        self.pg=pg
        self.cases=sql.Identifier(schema,"cases")
        self.notes=sql.Identifier(schema,"case_notes")
        self.attachments=sql.Identifier(schema,"case_attachments")

    def get(self,case_id):
        if not isinstance(case_id,str) or not 1<=len(case_id)<=160:raise ValueError("Invalid case id")
        with self.pg.transaction(read_only=True) as c:
            row=c.execute(sql.SQL("SELECT data_json FROM {} WHERE id=%s").format(self.cases),(case_id,)).fetchone()
            return json.loads(row["data_json"]) if row else None

    def page(self,*,after=None,limit=50,status=None):
        if type(limit)!=int or not 1<=limit<=100:raise ValueError("Invalid limit")
        if after is not None and (not isinstance(after,str) or len(after)>160):raise ValueError("Invalid cursor")
        if status is not None and (not isinstance(status,str) or len(status)>32):raise ValueError("Invalid status")
        filters=[];params=[]
        if after is not None:
            filters.append(sql.SQL('id COLLATE "C" > %s'));params.append(after)
        if status is not None:
            filters.append(sql.SQL("status=%s"));params.append(status)
        where=sql.SQL(" WHERE ")+sql.SQL(" AND ").join(filters) if filters else sql.SQL("")
        params.append(limit+1)
        query=sql.SQL('SELECT id,data_json FROM {}{} ORDER BY id COLLATE "C" LIMIT %s').format(self.cases,where)
        with self.pg.transaction(read_only=True) as c:
            rows=c.execute(query,params).fetchall()
        return {"cases":[json.loads(r["data_json"]) for r in rows[:limit]],
                "next_cursor":rows[limit-1]["id"] if len(rows)>limit else None}

    def related(self,case_id,limit=100):
        if not isinstance(case_id,str) or not 1<=len(case_id)<=160 or type(limit)!=int or not 1<=limit<=100:
            raise ValueError("Invalid related record request")
        with self.pg.transaction(read_only=True) as c:
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            result={}
            for key,table in (("notes",self.notes),("attachments",self.attachments)):
                rows=c.execute(sql.SQL('SELECT * FROM {} WHERE case_id=%s ORDER BY id COLLATE "C" LIMIT %s').format(table),(case_id,limit+1)).fetchall()
                result[key]=rows[:limit]
                result[key+"_truncated"]=len(rows)>limit
            return result
