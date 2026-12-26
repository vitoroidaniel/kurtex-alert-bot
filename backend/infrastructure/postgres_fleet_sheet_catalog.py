"""Native PostgreSQL Fleet Sheets catalog operations."""
import json
import uuid
from backend.core.fleet_sheet_rules import (
    ALLOWED_COLORS, ALLOWED_FONTS, COLUMN_TYPES, MUTABLE_COLUMN_TYPES,
    SYMBOL_SETS, ACCESS_LEVELS, SHEET_FILE_LIMIT, Conflict, Missing, columns, clean_name, meta, clean_access, _access_from_settings, formula_value, display_values, clean_option_colors, validate, validated_values, rules_apply, clean_style, clean_column_format, column_dependencies, protect_locked
)


import math
from datetime import date
from backend.core.fleet_sheet_rules import owner_id

FOLDER_LEVELS=("none","read","edit","create","manage")
FOLDER_SHEET_LEVEL={"none":"none","read":"read","edit":"full","create":"full","manage":"full"}
SHEET_LEVEL_RANK={"none":0,"read":1,"limited":2,"full":3,"admin":4}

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

    def clean_folder_access(self,raw):
        if not isinstance(raw,dict): raise ValueError("Invalid folder access")
        default=raw.get("default_level","none")
        if default not in ("none","read","edit","create"): raise ValueError("Invalid default folder access")
        members=raw.get("members",{})
        if not isinstance(members,dict) or len(members)>500: raise ValueError("Invalid folder members")
        if any(not isinstance(k,str) or not k.strip() or len(k)>64 or v not in FOLDER_LEVELS for k,v in members.items()):
            raise ValueError("Invalid member access")
        return {"default_level":default,"members":members}

    def folder(self,db,fid):
        row=db.execute("SELECT * FROM fleet_sheet_folders WHERE id=%s",(fid,)).fetchone()
        if not row: raise Missing()
        return row

    def folder_level(self,row,actor,manager=False):
        if manager or owner_id(row)==str(actor): return "manage"
        access=self.clean_folder_access(json.loads(row["access_json"]))
        return access["members"].get(str(actor),access["default_level"])

    def require_folder(self,db,fid,actor,manager,need="read"):
        row=self.folder(db,fid)
        level=self.folder_level(row,actor,manager)
        if FOLDER_LEVELS.index(level)<FOLDER_LEVELS.index(need): raise PermissionError("Folder access does not allow this action")
        return row,level

    def _sheet_access(self,db,sh,actor,manager=False):
        if manager: return "admin"
        folder=self.folder(db,sh["folder_id"]) if sh["folder_id"] else None
        settings=db.execute("SELECT data_json FROM fleet_sheet_settings WHERE sheet_id=%s",(sh["id"],)).fetchone()
        return self._effective_level(settings["data_json"] if settings else None,folder,actor)

    def _catalog(self,db,actor,manager,folder_id=None):
        # One snapshot and a fixed query count regardless of the number of sheets.
        folders={f["id"]:f for f in db.execute("SELECT * FROM fleet_sheet_folders")} if not manager else {}
        where="s.archived=0" if folder_id is None else "s.archived=0 AND s.folder_id=%s"
        ordering='s.name COLLATE "C",s.id COLLATE "C"' if folder_id is None else "lower(s.name),s.id"
        rows=db.execute("""
            SELECT s.*,cfg.data_json AS config,history.created_at,history.modified_at
            FROM fleet_sheets s
            LEFT JOIN fleet_sheet_settings cfg ON cfg.sheet_id=s.id
            LEFT JOIN (
                SELECT sheet_id, min(created_at) FILTER (WHERE action IN ('create','import_new_sheet')) AS created_at,
                       max(created_at) AS modified_at
                FROM fleet_sheet_audit GROUP BY sheet_id
            ) history ON history.sheet_id=s.id
            WHERE """+where+" ORDER BY "+ordering,() if folder_id is None else (folder_id,))
        visible=[]
        for sheet in rows:
            level="admin"
            if not manager:
                folder=folders.get(sheet["folder_id"])
                if sheet["folder_id"] and not folder:
                    continue
                level=self._effective_level(sheet["config"],folder,actor)
            if level!="none":
                visible.append({**meta(sheet),"access_level":level,
                                "created_at":sheet["created_at"],"modified_at":sheet["modified_at"]})
        return visible

    def _effective_level(self,config,folder,actor):
        access=_access_from_settings(json.loads(config) if config is not None else {})
        direct=access["members"].get(str(actor),access["default_level"])
        if folder is None:
            return direct
        inherited=FOLDER_SHEET_LEVEL[self.folder_level(folder,actor)]
        return min((direct,inherited),key=SHEET_LEVEL_RANK.get)

    def folder_meta(self,row,level,count=None):
        result={k:row[k] for k in ("id","name","created_by","created_at","modified_at","revision","description")}
        result["access_level"]=level
        result["owner_id"]=owner_id(row)
        if count is not None: result["sheet_count"]=count
        if level=="manage": result["access"]=json.loads(row["access_json"])
        return result

    def list_folders(self,actor,manager=False):
        with self.read_conn() as db:
            folders={f["id"]:f for f in db.execute("SELECT * FROM fleet_sheet_folders ORDER BY lower(name),id")}
            counts=dict.fromkeys(folders,0)
            for sh in db.execute("SELECT s.folder_id,c.data_json FROM fleet_sheets s LEFT JOIN fleet_sheet_settings c "
                                 "ON s.id=c.sheet_id WHERE s.archived=0 AND s.folder_id IS NOT NULL"):
                folder=folders.get(sh["folder_id"])
                if folder and (manager or self._effective_level(sh["data_json"],folder,actor)!="none"):
                    counts[folder["id"]]+=1
            return [self.folder_meta(f,level,counts[f["id"]]) for f in folders.values()
                    if (level:=self.folder_level(f,actor,manager))!="none"]

    def folder_contents(self,fid,actor,manager=False):
        """Return only sheets visible to this actor, from a single database snapshot."""
        with self.read_conn() as db:
            row,level=self.require_folder(db,fid,actor,manager,"read")
            visible=self._catalog(db,actor,manager,fid)
            return {"folder":self.folder_meta(row,level,len(visible)),"sheets":visible}

    def create_folder(self,name,actor,access=None):
        cfg=self.clean_folder_access(access if access is not None else {"default_level":"none","members":{}})
        fid=uuid.uuid4().hex
        with self.write_tx() as db:
            db.execute("INSERT INTO fleet_sheet_folders(id,name,created_by,access_json) VALUES(%s,%s,%s,%s)",(fid,clean_name(name),str(actor),json.dumps(cfg)))
            return self.folder_meta(self.folder(db,fid),"manage",0)

    def update_folder(self,fid,body,actor,manager=False):
        with self.write_tx() as db:
            row,_=self.require_folder(db,fid,actor,manager,"manage")
            if type(body.get("revision")) is not int or body["revision"]!=row["revision"]: raise Conflict()
            name=clean_name(body.get("name",row["name"]))
            cfg=self.clean_folder_access(body["access"]) if "access" in body else json.loads(row["access_json"])
            description=body.get("description",row["description"])
            if not isinstance(description,str) or len(description)>2000: raise ValueError("Description limit is 2000 characters")
            db.execute("UPDATE fleet_sheet_folders SET name=%s,access_json=%s,description=%s,revision=revision+1,modified_at=to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS') WHERE id=%s",(name,json.dumps(cfg),description.strip(),fid))
            return self.folder_meta(self.folder(db,fid),"manage")

    def delete_folder(self,fid,actor,manager=False):
        with self.write_tx() as db:
            self.require_folder(db,fid,actor,manager,"manage")
            if db.execute("SELECT 1 FROM fleet_sheets WHERE folder_id=%s AND archived=0",(fid,)).fetchone(): raise ValueError("Move sheets out before deleting this folder")
            db.execute("UPDATE fleet_sheets SET folder_id=NULL WHERE folder_id=%s AND archived=1",(fid,))
            db.execute("DELETE FROM fleet_sheet_folders WHERE id=%s",(fid,))

    def _ownership_resource(self,db,kind,rid,actor,manager):
        row=self.folder(db,rid) if kind=="folder" else self.sheet(db,rid)
        if not manager and owner_id(row)!=str(actor):
            raise PermissionError("Only the current owner or a manager can transfer ownership")
        if kind=="sheet" and self._sheet_access(db,row,actor,manager) not in ("full","admin"):
            raise PermissionError("Full sheet access is required to transfer ownership")
        return row

    def _eligible_owner(self,db,kind,row,profile):
        if str(profile["id"])==owner_id(row): return False
        if kind=="folder": return True
        # Never grant access to an otherwise inaccessible sheet or its parent folder.
        elevated=profile.get("role") in ("developer","super_admin","manager","admin")
        return self._sheet_access(db,row,str(profile["id"]),elevated) in ("full","admin")

    def ownership_options(self,kind,rid,actor,manager,profiles):
        with self.read_conn() as db:
            row=self._ownership_resource(db,kind,rid,actor,manager)
            return {"owner_id":owner_id(row),"revision":row["revision"],
                    "users":[p for p in profiles if self._eligible_owner(db,kind,row,p)]}

    def transfer_ownership(self,kind,rid,actor,manager,target,revision,actor_name=""):
        with self.write_tx() as db:
            row=self._ownership_resource(db,kind,rid,actor,manager)
            if type(revision) is not int or revision!=row["revision"]: raise Conflict()
            if not self._eligible_owner(db,kind,row,target):
                raise ValueError("New owner must be different and have full sheet access")
            previous=owner_id(row)
            new=str(target["id"])
            if kind=="folder":
                db.execute("UPDATE fleet_sheet_folders SET owner_id=%s,revision=revision+1,modified_at=to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS') WHERE id=%s",(new,rid))
            else:
                db.execute("UPDATE fleet_sheets SET owner_id=%s,revision=revision+1 WHERE id=%s",(new,rid))
                self.audit(db,rid,actor,"transfer_ownership: "+previous+" -> "+new,actor_name)
            db.execute("INSERT INTO fleet_sheet_ownership_audit(resource_type,resource_id,previous_owner,new_owner,actor) VALUES(%s,%s,%s,%s,%s)",(kind,rid,previous,new,str(actor)))
            return {"owner_id":new,"revision":row["revision"]+1}

    def move_sheet(self,sid,fid,actor,manager=False):
        if not manager: raise PermissionError("Only managers can move existing sheets between folders")
        with self.write_tx() as db:
            sh=self.sheet(db,sid)
            if fid: self.require_folder(db,fid,actor,manager,"create")
            db.execute("UPDATE fleet_sheets SET folder_id=%s,revision=revision+1 WHERE id=%s",(fid,sid))
            for affected in (sh["folder_id"],fid):
                if affected: db.execute("UPDATE fleet_sheet_folders SET modified_at=to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS') WHERE id=%s",(affected,))
            self.audit(db,sid,actor,"move_folder")
            return meta(self.sheet(db,sid))

    def effective_access(self,sid,actor_id,is_manager=False):
        with self.read_conn() as db:
            return self._sheet_access(db,self.sheet(db,sid),actor_id,is_manager)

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
            return self._catalog(db,actor_id,is_manager or actor_id is None)

    def create(self,name,actor,folder_id=None,manager=False):
        sid=uuid.uuid4().hex
        with self.write_tx() as db:
            if folder_id: self.require_folder(db,folder_id,actor,manager,"create")
            db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by,folder_id) VALUES(%s,%s,%s,%s,%s)",(sid,clean_name(name),json.dumps(columns()),actor,folder_id))
            if folder_id: db.execute("UPDATE fleet_sheet_folders SET modified_at=to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS') WHERE id=%s",(folder_id,))
            self.append_blank_rows(db,sid,50)
            self.audit(db,sid,actor,"create")
        return sid

    def import_new_sheets(self,workbooks, actor, token, folder_id=None, manager=False):
        """Create selected worksheet grids atomically; repeated requests are idempotent."""
        if not isinstance(token,str) or not 1<=len(token)<=100: raise ValueError("Invalid import token")
        if not 1<=len(workbooks)<=20: raise ValueError("Select 1–20 worksheets")
        with self.write_tx() as db:
            db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_import_receipts(actor TEXT NOT NULL, token TEXT NOT NULL, result_json TEXT NOT NULL, PRIMARY KEY(actor,token))")
            if folder_id:
                self.require_folder(db,folder_id,actor,manager,"create")
                token="folder:"+folder_id+":"+token
            receipt=db.execute("SELECT result_json FROM fleet_sheet_import_receipts WHERE actor=%s AND token=%s",(actor,token)).fetchone()
            if receipt: return json.loads(receipt[0])
            result=[]
            for name,headers,records in workbooks:
                name=clean_name(name)
                if not 1<=len(headers)<=100 or len(records)>10000 or len(headers)*len(records)>200000: raise ValueError("Import limit: 100 columns, 10,000 rows and 200,000 cells per worksheet")
                if any(len(r)!=len(headers) for r in records): raise ValueError("Invalid row width")
                cols=[self.import_column(h,records,i) for i,h in enumerate(headers)]
                sid=uuid.uuid4().hex
                db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by,folder_id) VALUES(%s,%s,%s,%s,%s)",(sid,name,json.dumps(cols),actor,folder_id))
                if folder_id: db.execute("UPDATE fleet_sheet_folders SET modified_at=to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS') WHERE id=%s",(folder_id,))
                for i,record in enumerate(records):
                    if len(record)!=len(cols): raise ValueError("Invalid row width")
                    vals={c["id"]:self.import_cell(c,v) for c,v in zip(cols,record) if v is not None}
                    db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(%s,%s,%s,%s)",(uuid.uuid4().hex,sid,i+1,json.dumps(vals,allow_nan=False)))
                self.audit(db,sid,actor,"import_new_sheet")
                result.append({"id":sid,"name":name,"rows":len(records),"columns":len(cols)})
            db.execute("INSERT INTO fleet_sheet_import_receipts(actor,token,result_json) VALUES(%s,%s,%s)",(actor,token,json.dumps(result)))
            return result


    def import_cell(self,col, value):
        if value is None or value == "": return None
        t=col["type"]
        if t=="checkbox":
            raw=str(value).strip().casefold()
            if raw in ("true","yes","1"): value=True
            elif raw in ("false","no","0"): value=False
            else: raise ValueError("Expected checkbox (yes/no, true/false, 1/0)")
        elif t in ("number","duration"):
            value=float(str(value).strip())
            if t=="duration":
                if not math.isfinite(value) or not value.is_integer(): raise ValueError("Expected whole minutes")
                value=int(value)
        elif t=="multiselect": value=[x.strip() for x in str(value).split(",") if x.strip()]
        elif t=="date":
            value=str(value).strip()
            if len(value)>10 and value[10] in ("T"," "):
                from datetime import datetime
                value=datetime.fromisoformat(value).date().isoformat()
        else: value=str(value)
        return validate(col,value)

    def import_column(self,header, records, index):
        import re
        name=clean_name(header)
        vals=[str(r[index]).strip() for r in records if r[index] is not None and str(r[index]).strip()]
        kind="text"
        if vals and all(v.casefold() in ("true","false") for v in vals):
            kind="checkbox"
        elif vals and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}",v) for v in vals):
            try:
                for v in vals: date.fromisoformat(v)
                kind="date"
            except ValueError: pass
        elif vals and re.search(r"\b(amount|cost|price|total|quantity|qty|count|mileage|odometer)\b",name,re.I) and all(re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?",v) for v in vals):
            if all(math.isfinite(float(v)) and abs(float(v))<=1e100 for v in vals): kind="number"
        return {"id":uuid.uuid4().hex,"name":name,"type":kind,"format":clean_column_format({}),"locked":False}

    def import_into_sheet(self,sid, grid, actor, manager, token, actor_name="", mapping=None):
        """Append a worksheet with automatic columns in one transaction."""
        if not isinstance(token,str) or not 1<=len(token)<=100: raise ValueError("Invalid import token")
        _,headers,records=grid
        if not 1<=len(headers)<=100 or len(records)>10000 or len(headers)*len(records)>200000:
            raise ValueError("Worksheet exceeds import limits")
        if not records: raise ValueError("Worksheet has no data rows")
        if any(len(r)!=len(headers) for r in records): raise ValueError("Invalid row width")
        if mapping is not None and (not isinstance(mapping,list) or len(mapping)!=len(headers) or any(x is not None and not isinstance(x,str) for x in mapping)):
            raise ValueError("Invalid column mapping")
        with self.write_tx() as db:
            sh=self.sheet(db,sid)
            cfg=self.settings(db,sid)
            if self._sheet_access(db,sh,actor,manager) not in ("full","admin"): raise PermissionError("Full sheet access required")
            db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_import_receipts(actor TEXT NOT NULL, token TEXT NOT NULL, result_json TEXT NOT NULL, PRIMARY KEY(actor,token))")
            key="into:"+sid+":"+token
            receipt=db.execute("SELECT result_json FROM fleet_sheet_import_receipts WHERE actor=%s AND token=%s",(actor,key)).fetchone()
            if receipt: return json.loads(receipt[0])
            cols=json.loads(sh["columns_json"])
            lookup={c["name"].strip().casefold():c for c in cols}
            byid={c["id"]:c for c in cols}
            mapped=[]; used=set(); created=0
            for i,h in enumerate(headers):
                target=mapping[i] if mapping is not None else None
                if target=="skip":
                    mapped.append(None);continue
                if target not in (None,"new"):
                    c=byid.get(target)
                    if c is None: raise ValueError("Mapped column no longer exists")
                else:
                    c=lookup.get(h.strip().casefold()) if target!="new" else None
                    if c is None:
                        name=h
                        n=2
                        while name.strip().casefold() in lookup:
                            suffix=" ("+str(n)+")";name=h[:100-len(suffix)]+suffix;n+=1
                        c=self.import_column(name,records,i)
                        cols.append(c);lookup[c["name"].strip().casefold()]=c;created+=1
                if c["type"]=="formula": raise ValueError("Column '"+h+"' maps to a calculated column; choose another destination")
                if c.get("locked") and not manager: raise PermissionError("Column '"+h+"' is locked")
                if c["id"] in used: raise ValueError("Multiple file columns map to '"+c["name"]+"'")
                used.add(c["id"]);mapped.append(c)
            if not used: raise ValueError("Select at least one column")
            if len(cols)>100: raise ValueError("Sheet limit is 100 columns")
            values=[]
            for rownum,row in enumerate(records,1):
                vals={}
                for h,c,v in zip(headers,mapped,row):
                    if c is None or v is None or v=="": continue
                    try: vals[c["id"]]=self.import_cell(c,v)
                    except (ValueError,TypeError,OverflowError) as e:
                        raise ValueError("Data row "+str(rownum)+", column '"+h+"': "+str(e)) from e
                if not vals: continue
                vals=rules_apply(cfg,vals)
                protect_locked(cols,{},vals,manager)
                values.append(vals)
            if not values: raise ValueError("No data remains in selected columns")
            blanks=db.execute("SELECT id FROM fleet_sheet_rows r WHERE sheet_id=%s AND values_json='{}' AND revision=1 AND NOT EXISTS (SELECT 1 FROM fleet_sheet_comments WHERE row_id=r.id) AND NOT EXISTS (SELECT 1 FROM fleet_sheet_files WHERE row_id=r.id) AND NOT EXISTS (SELECT 1 FROM fleet_sheet_cell_styles WHERE row_id=r.id) ORDER BY position,id LIMIT %s",(sid,len(values))).fetchall()
            for r,val in zip(blanks,values):
                db.execute("UPDATE fleet_sheet_rows SET values_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(val,allow_nan=False),r["id"]))
            extra=values[len(blanks):]
            pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=%s",(sid,)).fetchone()[0]
            if pos+len(extra)-1>100000: raise ValueError("Row limit reached")
            self._many(db,"INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(%s,%s,%s,%s)",[(uuid.uuid4().hex,sid,pos+i,json.dumps(v,allow_nan=False)) for i,v in enumerate(extra)])
            db.execute("UPDATE fleet_sheets SET columns_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(cols),sid))
            self.audit(db,sid,actor,"import_workbook",actor_name)
            result=[{"id":sid,"name":sh["name"],"rows":len(values),"columns":len(cols),"created_columns":created}]
            db.execute("INSERT INTO fleet_sheet_import_receipts(actor,token,result_json) VALUES(%s,%s,%s)",(actor,key,json.dumps(result)))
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
            order='position,id COLLATE "C"'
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
