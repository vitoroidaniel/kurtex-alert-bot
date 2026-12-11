"""Native PostgreSQL Fleet Sheets catalog operations."""
import json
import uuid
from backend.core.fleet_sheet_rules import (
    ALLOWED_COLORS, ALLOWED_FONTS, COLUMN_TYPES, MUTABLE_COLUMN_TYPES,
    SYMBOL_SETS, ACCESS_LEVELS, SHEET_FILE_LIMIT, Conflict, Missing, columns, clean_name, meta, clean_access, _access_from_settings, formula_value, display_values, clean_option_colors, validate, validated_values, rules_apply, clean_style, clean_column_format, column_dependencies, protect_locked
)


class FleetSheetCatalog:
    def append_blank_rows(self,db,sid,count):
        pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=%s",(sid,)).fetchone()[0]
        if pos+count-1>100000: raise ValueError("Row limit reached")
        self._many(db,"INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(%s,%s,%s,%s)",[(uuid.uuid4().hex,sid,pos+i,"{}") for i in range(count)])

    def sheet(self,db, sid):
        s = db.execute("SELECT * FROM fleet_sheets WHERE id=%s AND archived=0",(sid,)).fetchone()
        if not s: raise Missing()
        return s

    def audit(self,db,sid,actor,action,actor_name=""):
        cur=db.execute("INSERT INTO fleet_sheet_audit(sheet_id,actor,actor_name,action) VALUES(%s,%s,%s,%s) RETURNING id",(sid,actor,str(actor_name or "")[:100],action))
        return cur.fetchone()["id"]

    def effective_access(self,sid,actor_id,is_manager=False):

        with self.read_conn() as db:
            self.sheet(db,sid)
            if is_manager: return "admin"
            acc=_access_from_settings(self.settings(db,sid))
            return acc["members"].get(str(actor_id),acc["default_level"])

    def get_access(self,sid):

        with self.read_conn() as db:
            sh=self.sheet(db,sid)
            return {"access":_access_from_settings(self.settings(db,sid)),"revision":sh["revision"]}

    def save_access(self,sid,body,actor,actor_name=""):

        acc=clean_access(body)
        with self.write_tx() as db:
            self.sheet(db,sid)
            cfg=self.settings(db,sid)
            cfg["access"]=acc
            db.execute("INSERT INTO fleet_sheet_settings(sheet_id,data_json) VALUES(%s,%s) ON CONFLICT(sheet_id) DO UPDATE SET data_json=excluded.data_json",(sid,json.dumps(cfg)))
            db.execute("UPDATE fleet_sheets SET revision=revision+1 WHERE id=%s",(sid,))
            self.audit(db,sid,actor,"access_update",actor_name)
        return acc

    def list_sheets(self,actor_id=None,is_manager=True):

        with self.read_conn() as db:
            rows=db.execute("SELECT * FROM fleet_sheets WHERE archived=0 ORDER BY name,id").fetchall()
            if is_manager or actor_id is None:
                return [{**meta(s),"access_level":"admin"} for s in rows]
            settings_map={r["sheet_id"]:json.loads(r["data_json"]) for r in db.execute("SELECT sheet_id,data_json FROM fleet_sheet_settings")}
            out=[]
            uid=str(actor_id)
            for s in rows:
                acc=_access_from_settings(settings_map.get(s["id"],{}))
                lvl=acc["members"].get(uid,acc["default_level"])
                if lvl!="none":
                    out.append({**meta(s),"access_level":lvl})
            return out

    def create(self,name,actor):

        sid=uuid.uuid4().hex
        with self.write_tx() as db:
            db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by) VALUES(%s,%s,%s,%s)",(sid,clean_name(name),json.dumps(columns()),actor))
            self.append_blank_rows(db,sid,50)
            self.audit(db,sid,actor,"create")
        return sid

    def import_new_sheets(self,workbooks, actor, token):
        """Create selected worksheet grids atomically; repeated requests are idempotent."""

        if not isinstance(token,str) or not 1<=len(token)<=100: raise ValueError("Invalid import token")
        if not 1<=len(workbooks)<=20: raise ValueError("Select 1–20 worksheets")
        with self.write_tx() as db:
            receipt=db.execute("SELECT result_json FROM fleet_sheet_import_receipts WHERE actor=%s AND token=%s",(actor,token)).fetchone()
            if receipt: return json.loads(receipt[0])
            result=[]
            for name,headers,records in workbooks:
                name=clean_name(name)
                if not 1<=len(headers)<=100 or len(records)>2000: raise ValueError("Import limit: 100 columns and 2,000 rows per worksheet")
                cols=[{"id":uuid.uuid4().hex,"name":clean_name(h),"type":"text","format":clean_column_format({}),"locked":False} for h in headers]
                sid=uuid.uuid4().hex
                db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by) VALUES(%s,%s,%s,%s)",(sid,name,json.dumps(cols),actor))
                for i,record in enumerate(records):
                    if len(record)!=len(cols): raise ValueError("Invalid row width")
                    vals={c["id"]:validate(c,v) for c,v in zip(cols,record) if v is not None}
                    db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(%s,%s,%s,%s)",(uuid.uuid4().hex,sid,i+1,json.dumps(vals,allow_nan=False)))
                self.audit(db,sid,actor,"import_new_sheet")
                result.append({"id":sid,"name":name,"rows":len(records),"columns":len(cols)})
            db.execute("INSERT INTO fleet_sheet_import_receipts(actor,token,result_json) VALUES(%s,%s,%s)",(actor,token,json.dumps(result)))
            return result

    def settings(self,db,sid):
        r=db.execute("SELECT data_json FROM fleet_sheet_settings WHERE sheet_id=%s",(sid,)).fetchone()
        return json.loads(r[0]) if r else {"views":[],"rules":[]}

    def detail(self,sid,offset,limit,q="",sort="",direction="asc",filter_col=""):

        with self.read_conn() as db:

            s=self.sheet(db,sid)
            cols=json.loads(s["columns_json"])
            where="sheet_id=%s"
            args=[sid]
            if q:
                if filter_col:
                    if not any(c["id"]==filter_col and c["type"]!="formula" for c in cols): raise ValueError("Invalid filter column")
                    where+=" AND strpos(lower(COALESCE(values_json::jsonb ->> %s::text,'')),lower(%s))>0"
                    args.extend([filter_col,q[:200]])
                else:
                    where+=" AND EXISTS (SELECT 1 FROM jsonb_each_text(values_json::jsonb) WHERE strpos(lower(value),lower(%s))>0)"
                    args.append(q[:200])
            order="position,id"
            col=next((c for c in cols if c["id"]==sort),None)
            if col and col["type"]!="formula":
                order="NULLIF(values_json::jsonb -> %s::text,'null'::jsonb) "+("DESC NULLS LAST" if direction=="desc" else "ASC NULLS FIRST")+",position,id"
                order_args=[col["id"]]
            else: order_args=[]
            rows=db.execute("SELECT * FROM fleet_sheet_rows WHERE "+where+" ORDER BY "+order+" LIMIT %s OFFSET %s",(*args,*order_args,limit,offset)).fetchall()
            total=db.execute("SELECT COUNT(*) FROM fleet_sheet_rows WHERE "+where,args).fetchone()[0]
            cursor=db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=%s",(sid,)).fetchone()[0]
            styles={}
            comment_counts={}
            file_counts={}
            if rows:
                ids=[r["id"] for r in rows]
                placeholders=",".join("%s" for _ in ids)
                for st in db.execute("SELECT row_id,column_id,style_json FROM fleet_sheet_cell_styles WHERE row_id IN ("+placeholders+")",ids):
                    styles.setdefault(st["row_id"],{})[st["column_id"]]=json.loads(st["style_json"])
                for cc in db.execute("SELECT row_id,COUNT(*) AS cnt FROM fleet_sheet_comments WHERE row_id IN ("+placeholders+") GROUP BY row_id",ids):
                    comment_counts[cc["row_id"]]=cc["cnt"]
                for fc in db.execute("SELECT row_id,COUNT(*) AS cnt FROM fleet_sheet_files WHERE row_id IN ("+placeholders+") GROUP BY row_id",ids):
                    file_counts[fc["row_id"]]=fc["cnt"]
            return {"sheet":meta(s),"rows":[{"id":r["id"],"revision":r["revision"],"values":display_values(cols,json.loads(r["values_json"])),"stored_values":json.loads(r["values_json"]),"styles":styles.get(r["id"],{}),"comment_count":comment_counts.get(r["id"],0),"file_count":file_counts.get(r["id"],0)} for r in rows],"total":total,"cursor":cursor,"settings":self.settings(db,sid)}
