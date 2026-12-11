"""Native PostgreSQL Fleet Sheets grid operations."""
import json
import uuid
from backend.core.fleet_sheet_rules import (
    ALLOWED_COLORS, ALLOWED_FONTS, COLUMN_TYPES, MUTABLE_COLUMN_TYPES,
    SYMBOL_SETS, ACCESS_LEVELS, SHEET_FILE_LIMIT, Conflict, Missing, columns, clean_name, meta, clean_access, _access_from_settings, formula_value, display_values, clean_option_colors, validate, validated_values, rules_apply, clean_style, clean_column_format, column_dependencies, protect_locked
)


class FleetSheetGrid:
    def mutate(self,sid,body,actor,manager,actor_name=""):

        op=body.get("op")
        if not isinstance(op,str): raise ValueError("Invalid operation")
        if op in ("cell","restore","delete_row","style","insert_row") and not isinstance(body.get("row"),str): raise ValueError("Invalid row ID")
        with self.write_tx() as db:
            s=self.sheet(db,sid)
            if not manager:
                acc=_access_from_settings(self.settings(db,sid))
                level=acc['members'].get(str(actor),acc['default_level'])
                if level in ('none','read'):
                    raise PermissionError('Sheet write access required')
                if level=='limited' and op not in ('cell','restore','style'):
                    raise PermissionError('Full sheet access required')
            if op in ("rename","column","archive","format","settings","reorder_column","resize_column","column_properties","delete_column"):
                if not manager:
                    acc=_access_from_settings(self.settings(db,sid))
                    if acc["members"].get(str(actor),acc["default_level"])!="full":
                        raise PermissionError("Full sheet access required")
                    if op in ("archive","delete_column"):
                        raise PermissionError("Manager access required")
                    if op=="column" and body.get("locked"):
                        raise PermissionError("Only managers can lock columns")
                    if op in ("column_properties","format"):
                        target=next((c for c in json.loads(s["columns_json"]) if c["id"]==body.get("column")),None)
                        if target and target.get("locked"):
                            raise PermissionError("Column is locked")
                        if op=="column_properties" and body.get("locked"):
                            raise PermissionError("Only managers can lock columns")
                if type(body.get("revision")) is not int or body.get("revision")!=s["revision"]: raise Conflict()
                if op=="rename":
                    db.execute("UPDATE fleet_sheets SET name=%s,revision=revision+1 WHERE id=%s",(clean_name(body.get("name")),sid))
                elif op=="archive":
                    db.execute("UPDATE fleet_sheets SET archived=1,revision=revision+1 WHERE id=%s",(sid,))
                elif op=="settings":
                    cfg=body.get("settings")
                    cols=json.loads(s["columns_json"])
                    ids={c["id"] for c in cols}
                    checks={c["id"] for c in cols if c["type"]=="checkbox"}
                    if not isinstance(cfg,dict) or not isinstance(cfg.get("views"),list) or not isinstance(cfg.get("rules"),list) or len(cfg["views"])>20 or len(cfg["rules"])>20: raise ValueError("Invalid settings")
                    views=[]
                    for v in cfg["views"]:
                        if not isinstance(v,dict) or not isinstance(v.get("q",""),str) or not isinstance(v.get("sort",""),str) or v.get("sort","") not in ids|{""}: raise ValueError("Invalid view")
                        views.append({"name":clean_name(v.get("name")),"q":v.get("q","")[:200],"sort":v.get("sort",""),"direction":"desc" if v.get("direction")=="desc" else "asc"})
                    rules=[]
                    for r in cfg["rules"]:
                        if not isinstance(r,dict) or not isinstance(r.get("source"),str) or not isinstance(r.get("target"),str) or r.get("source") not in checks or r.get("target") not in checks or r["source"]==r["target"]: raise ValueError("Rules require distinct checkbox columns")
                        rules.append({"source":r["source"],"target":r["target"]})
                    prev_cfg=self.settings(db,sid)
                    if not manager and rules!=prev_cfg.get("rules",[]):
                        raise PermissionError("Only managers can change shared automation rules")
                    next_cfg={"views":views,"rules":rules}
                    if "access" in prev_cfg: next_cfg["access"]=prev_cfg["access"]
                    db.execute("INSERT INTO fleet_sheet_settings(sheet_id,data_json) VALUES(%s,%s) ON CONFLICT(sheet_id) DO UPDATE SET data_json=excluded.data_json",(sid,json.dumps(next_cfg)))
                    db.execute("UPDATE fleet_sheets SET revision=revision+1 WHERE id=%s",(sid,))
                elif op in ("column_properties","delete_column"):
                    cols=json.loads(s["columns_json"])
                    cid=body.get("column")
                    c=next((c for c in cols if c["id"]==cid),None)
                    if not c: raise ValueError("Unknown column")
                    cfg=self.settings(db,sid)
                    if op=="delete_column":
                        if column_dependencies(cols,cfg,cid): raise ValueError("Remove dependent formulas or automation rules first")
                        fields=db.execute("SELECT fields_json FROM fleet_sheet_summary_fields WHERE sheet_id=%s",(sid,)).fetchone()
                        if fields and any(f.get("column")==cid for f in json.loads(fields[0])): raise ValueError("Remove dependent summary fields first")
                        cols=[x for x in cols if x["id"]!=cid]
                        db.execute("UPDATE fleet_sheet_rows SET values_json=(values_json::jsonb - %s::text)::text,revision=revision+1 WHERE sheet_id=%s AND jsonb_exists(values_json::jsonb,%s)",(cid,sid,cid))
                        db.execute("DELETE FROM fleet_sheet_cell_styles WHERE column_id=%s AND row_id IN (SELECT id FROM fleet_sheet_rows WHERE sheet_id=%s)",(cid,sid))
                        for v in cfg.get("views",[]):
                            if v.get("sort")==cid: v["sort"]=""
                            if v.get("filter_col")==cid: v["filter_col"]=""; v["q"]=""
                        db.execute("INSERT INTO fleet_sheet_settings(sheet_id,data_json) VALUES(%s,%s) ON CONFLICT(sheet_id) DO UPDATE SET data_json=excluded.data_json",(sid,json.dumps(cfg)))
                    else:
                        if "name" in body: c["name"]=clean_name(body["name"])
                        if "description" in body:
                            desc=body["description"]
                            if not isinstance(desc,str) or len(desc)>1000: raise ValueError("Description limit is 1000 characters")
                            c["description"]=desc.strip()
                        if "locked" in body:
                            if type(body["locked"]) is not bool: raise ValueError("Invalid lock")
                            c["locked"]=body["locked"]
                        if "format" in body and body["format"] is not None:
                            c["format"]=clean_column_format(body["format"])
                        if "type" in body and body["type"]!=c["type"]:
                            kind=body["type"]
                            if kind not in MUTABLE_COLUMN_TYPES or c["type"]=="formula" or column_dependencies(cols,cfg,cid): raise ValueError("Cannot change this column type")
                            fields=db.execute("SELECT fields_json FROM fleet_sheet_summary_fields WHERE sheet_id=%s",(sid,)).fetchone()
                            if fields and any(f.get("column")==cid for f in json.loads(fields[0])): raise ValueError("Remove dependent summary fields first")
                            if db.execute("SELECT 1 FROM fleet_sheet_rows WHERE sheet_id=%s AND NULLIF(values_json::jsonb -> %s::text,'null'::jsonb) IS NOT NULL LIMIT 1",(sid,cid)).fetchone(): raise ValueError("Clear existing values before changing column type")
                            c["type"]=kind
                            c.pop("options",None)
                            c.pop("option_colors",None)
                            c.pop("symbol_set",None)
                        if "options" in body and c["type"] in ("select","multiselect"):
                            opts=body["options"]
                            if not isinstance(opts,list) or not 1<=len(opts)<=50: raise ValueError("1–50 options required")
                            opts=list(dict.fromkeys(clean_name(v) for v in opts))
                            for row in db.execute("SELECT DISTINCT NULLIF(values_json::jsonb -> %s::text,'null'::jsonb) AS v FROM fleet_sheet_rows WHERE sheet_id=%s",(cid,sid)):
                                val_raw=row["v"]
                                if val_raw is None: continue
                                if c["type"]=="multiselect":
                                    try:
                                        arr=json.loads(val_raw) if isinstance(val_raw,str) else val_raw
                                    except Exception:
                                        arr=[]
                                    if isinstance(arr,list) and any(item not in opts for item in arr):
                                        raise ValueError("An existing value uses a removed option")
                                elif val_raw not in opts:
                                    raise ValueError("An existing value uses a removed option")
                            c["options"]=opts
                        if "option_colors" in body and c["type"] in ("select","multiselect"):
                            oc=clean_option_colors(body["option_colors"],c.get("options",[]))
                            if oc: c["option_colors"]=oc
                            else: c.pop("option_colors",None)
                        if "symbol_set" in body and c["type"]=="symbols":
                            sset=body["symbol_set"] or "dots"
                            if sset not in SYMBOL_SETS: raise ValueError("Invalid symbol set")
                            if sset!=c.get("symbol_set","dots"):
                                allowed=SYMBOL_SETS[sset]
                                for row in db.execute("SELECT DISTINCT NULLIF(values_json::jsonb -> %s::text,'null'::jsonb) AS v FROM fleet_sheet_rows WHERE sheet_id=%s",(cid,sid)):
                                    if row["v"] is not None and row["v"] not in allowed:
                                        raise ValueError("Clear existing symbols before switching symbol set")
                                c["symbol_set"]=sset
                        if c["type"] in ("select","multiselect") and not c.get("options"): raise ValueError("Dropdown requires options")
                    db.execute("UPDATE fleet_sheets SET columns_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(cols),sid))
                elif op=="resize_column":
                    cols=json.loads(s["columns_json"])
                    c=next((c for c in cols if c["id"]==body.get("column")),None)
                    w=body.get("width")
                    if not c or type(w) is not int or not 75<=w<=600: raise ValueError("Invalid width")
                    c["width"]=w
                    db.execute("UPDATE fleet_sheets SET columns_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(cols),sid))
                elif op=="reorder_column":
                    cols=json.loads(s["columns_json"])
                    target=next((i for i,c in enumerate(cols) if c["id"]==body.get("column")),None)
                    if target is None: raise ValueError("Invalid column move")
                    if "target" in body:
                        anchor=next((i for i,c in enumerate(cols) if c["id"]==body.get("target")),None)
                        if anchor is None or anchor==target: raise ValueError("Invalid column destination")
                        moved=cols[target]
                        inverse={"column":moved["id"],"target":cols[target+1 if target+1<len(cols) else target-1]["id"],"after":target==len(cols)-1}
                        cols.pop(target)
                        dest=next(i for i,c in enumerate(cols) if c["id"]==body["target"])+(1 if body.get("after") is True else 0)
                        cols.insert(dest,moved)
                    else:
                        delta=body.get("delta")
                        if type(delta) is not int or delta not in (-1,1): raise ValueError("Invalid column move")
                        dest=target+delta
                        if not 0<=dest<len(cols): raise ValueError("Column is already at the edge")
                        inverse={"column":cols[target]["id"],"target":cols[dest]["id"],"after":delta<0}
                        cols[target],cols[dest]=cols[dest],cols[target]
                    db.execute("UPDATE fleet_sheets SET columns_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(cols),sid))
                elif op=="format":
                    cols=json.loads(s["columns_json"])
                    c=next((c for c in cols if c["id"]==body.get("column")),None)
                    if not c: raise ValueError("Unknown column")
                    c["name"]=clean_name(body.get("name",c["name"]))
                    c["format"]=clean_column_format(body.get("format",{}))
                    db.execute("UPDATE fleet_sheets SET columns_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(cols),sid))
                else:
                    cols=json.loads(s["columns_json"])
                    kind=body.get("type")
                    if kind not in COLUMN_TYPES or len(cols)>=100: raise ValueError("Invalid column type or column limit reached")
                    col={"id":uuid.uuid4().hex,"name":clean_name(body.get("name")),"type":kind}
                    desc=body.get("description","")
                    if not isinstance(desc,str) or len(desc)>1000: raise ValueError("Description limit is 1000 characters")
                    if desc.strip(): col["description"]=desc.strip()
                    if body.get("locked") is True: col["locked"]=True
                    if body.get("format"): col["format"]=clean_column_format(body.get("format"))
                    if kind=="formula":
                        f=body.get("formula")
                        if not isinstance(f,dict) or f.get("op") not in ("add","subtract","multiply","divide","sum","count","if"): raise ValueError("Invalid formula")
                        first=next((c for c in cols if c["id"]==f.get("a")),None)
                        second=next((c for c in cols if c["id"]==f.get("b")),None)
                        if not first or not second: raise ValueError("Select two existing source columns")
                        if f["op"]=="if" and (first["type"]!="checkbox" or second["type"]!="number"): raise ValueError("IF requires checkbox and number")
                        if f["op"] not in ("if","count") and (first["type"]!="number" or second["type"]!="number"): raise ValueError("Arithmetic requires number columns")
                        if first["type"]=="formula" or second["type"]=="formula": raise ValueError("Nested formulas are not supported")
                        col["formula"]={"op":f["op"],"a":first["id"],"b":second["id"]}
                    if kind in ("select","multiselect"):
                        opts=body.get("options")
                        if not isinstance(opts,list) or not 1<=len(opts)<=50: raise ValueError("1–50 options required")
                        col["options"]=list(dict.fromkeys(clean_name(v) for v in opts))
                        if body.get("option_colors"):
                            oc=clean_option_colors(body.get("option_colors"),col["options"])
                            if oc: col["option_colors"]=oc
                    if kind=="symbols":
                        sset=body.get("symbol_set") or "dots"
                        if sset not in SYMBOL_SETS: raise ValueError("Invalid symbol set")
                        if sset!="dots": col["symbol_set"]=sset
                    anchor=body.get("before") or body.get("after")
                    if anchor is None: cols.append(col)
                    else:
                        index=next((i for i,c in enumerate(cols) if c["id"]==anchor),None)
                        if index is None: raise ValueError("Unknown column")
                        cols.insert(index if body.get("before") else index+1,col)
                    db.execute("UPDATE fleet_sheets SET columns_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(cols),sid))
            elif op=="add_rows":
                n=body.get("count",50)
                if type(n) is not int or not 1<=n<=500: raise ValueError("Add 1–500 rows")
                self.append_blank_rows(db,sid,n)
            elif op=="move_row":
                if not manager:
                    acc=_access_from_settings(self.settings(db,sid))
                    if acc["members"].get(str(actor),acc["default_level"])!="full": raise PermissionError("Full sheet access required")
                expected=body.get("cursor")
                actual=db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=%s",(sid,)).fetchone()[0]
                if type(expected) is not int or expected!=actual: raise Conflict()
                ordered=db.execute("SELECT id,position FROM fleet_sheet_rows WHERE sheet_id=%s ORDER BY position,id",(sid,)).fetchall()
                ids=[r["id"] for r in ordered]
                source,target=body.get("row"),body.get("target")
                if source not in ids or target not in ids: raise Missing()
                if source==target: raise ValueError("Choose a different row")
                idx=ids.index(source)
                inverse={"row":source,"target":ids[idx+1] if idx+1<len(ids) else ids[idx-1],"below":idx==len(ids)-1}
                moved=list(ids);moved.remove(source);moved.insert(moved.index(target)+(1 if body.get("below") is True else 0),source)
                self._many(db,"UPDATE fleet_sheet_rows SET position=%s WHERE sheet_id=%s AND id=%s",[(ordered[i]["position"],sid,rid) for i,rid in enumerate(moved) if rid!=ids[i]])
            elif op=="restore_deleted_row":
                if not manager: raise PermissionError("Manager access required")
                snap=db.execute("SELECT snapshot_json FROM fleet_sheet_deleted_rows WHERE id=%s AND sheet_id=%s",(body.get("row"),sid)).fetchone()
                if not snap: raise Missing()
                snap=json.loads(snap[0]);r=snap["row"];cols=json.loads(s["columns_json"])
                vals=validated_values(cols,json.loads(r["values_json"]))
                if db.execute("SELECT 1 FROM fleet_sheet_rows WHERE id=%s",(r["id"],)).fetchone(): raise Conflict()
                pos=r["position"]
                db.execute("UPDATE fleet_sheet_rows SET position=position+1 WHERE sheet_id=%s AND position>=%s",(sid,pos))
                db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json,revision) VALUES(%s,%s,%s,%s,%s)",(r["id"],sid,pos,json.dumps(vals),r["revision"]+1))
                for st in snap["styles"]:
                    if not any(c["id"]==st["column_id"] for c in cols): raise ValueError("Column structure changed; row remains in recovery storage")
                    db.execute("INSERT INTO fleet_sheet_cell_styles(row_id,column_id,style_json) VALUES(%s,%s,%s)",(r["id"],st["column_id"],st["style_json"]))
                db.execute("DELETE FROM fleet_sheet_deleted_rows WHERE id=%s",(r["id"],))
            elif op=="restore_rows":
                entries=body.get("rows")
                if not isinstance(entries,list) or not 1<=len(entries)<=1000: raise ValueError("Invalid restore")
                cols=json.loads(s["columns_json"]);restored=[];seen=set()
                for entry in entries:
                    if not isinstance(entry,dict) or not isinstance(entry.get("row"),str) or entry["row"] in seen: raise ValueError("Invalid row")
                    rid=entry["row"];seen.add(rid)
                    r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=%s AND id=%s",(sid,rid)).fetchone()
                    if not r: raise Missing()
                    if type(entry.get("revision")) is not int or entry["revision"]!=r["revision"]: raise Conflict()
                    before=json.loads(r["values_json"]);vals=validated_values(cols,entry.get("values"))
                    protect_locked(cols,before,vals,manager)
                    db.execute("UPDATE fleet_sheet_rows SET values_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(vals,allow_nan=False),rid))
                    restored.append({"row":rid,"revision":r["revision"]+1,"values":before})
            elif op=="insert_row":
                r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=%s AND id=%s",(sid,body.get("row"))).fetchone()
                if not r: raise Missing()
                if r["revision"]!=body.get("revision"): raise Conflict()
                pos=r["position"]+(1 if body.get("below") is True else 0)
                if db.execute("SELECT COALESCE(MAX(position),0) FROM fleet_sheet_rows WHERE sheet_id=%s",(sid,)).fetchone()[0]>=100000: raise ValueError("Row limit reached")
                db.execute("UPDATE fleet_sheet_rows SET position=position+1 WHERE sheet_id=%s AND position>=%s",(sid,pos))
                db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(%s,%s,%s,%s)",(uuid.uuid4().hex,sid,pos,"{}"))
            elif op=="style":
                r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=%s AND id=%s",(sid,body.get("row"))).fetchone()
                if not r: raise Missing()
                if type(body.get("revision")) is not int or r["revision"]!=body["revision"]: raise Conflict()
                col=body.get("column")
                target=next((c for c in json.loads(s["columns_json"]) if c["id"]==col),None)
                if not target: raise ValueError("Unknown column")
                if target.get("locked") and not manager: raise PermissionError("Column is locked")
                st=clean_style(body.get("style"))
                if st:
                    db.execute("INSERT INTO fleet_sheet_cell_styles(row_id,column_id,style_json) VALUES(%s,%s,%s) ON CONFLICT(row_id,column_id) DO UPDATE SET style_json=excluded.style_json",(r["id"],col,json.dumps(st)))
                else: db.execute("DELETE FROM fleet_sheet_cell_styles WHERE row_id=%s AND column_id=%s",(r["id"],col))
                db.execute("UPDATE fleet_sheet_rows SET revision=revision+1 WHERE id=%s",(r["id"],))
            elif op=="paste":
                edits=body.get("edits")
                if not isinstance(edits,list) or not 1<=len(edits)<=1000: raise ValueError("Paste 1–1000 cells at a time")
                cols=json.loads(s["columns_json"]); lookup={c["id"]:c for c in cols}; grouped={}
                for e in edits:
                    if not isinstance(e,dict) or not isinstance(e.get("row"),str) or not isinstance(e.get("column"),str) or e["column"] not in lookup: raise ValueError("Invalid cell")
                    rid=e["row"]
                    if rid not in grouped:
                        r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=%s AND id=%s",(sid,rid)).fetchone()
                        if not r: raise Missing()
                        original=json.loads(r["values_json"]); grouped[rid]=(r["revision"],dict(original),original)
                    rev,vals,_=grouped[rid]
                    if type(e.get("revision")) is not int or rev!=e["revision"]: raise Conflict()
                    vals[e["column"]]=validate(lookup[e["column"]],e.get("value"))
                cfg=self.settings(db,sid)
                restored=[]
                for rid,(rev,vals,original) in grouped.items():
                    vals=rules_apply(cfg,vals)
                    protect_locked(cols,original,vals,manager)
                    db.execute("UPDATE fleet_sheet_rows SET values_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(vals,allow_nan=False),rid))
                    restored.append({"row":rid,"revision":rev+1,"values":original})
            elif op in ("row","import"):
                cols=json.loads(s["columns_json"])
                incoming=body.get("rows") if op=="import" else [body.get("values",{})]
                if not isinstance(incoming,list) or not 1<=len(incoming)<=2000: raise ValueError("Import 1–2000 rows at a time")
                config=self.settings(db,sid)
                values=[rules_apply(config,validated_values(cols,v)) for v in incoming]
                for v in values: protect_locked(cols,{},v,manager)
                if op=="import" or (op=="row" and body.get("values")):
                    blanks=db.execute("SELECT id FROM fleet_sheet_rows r WHERE sheet_id=%s AND values_json='{}' AND revision=1 AND NOT EXISTS (SELECT 1 FROM fleet_sheet_comments WHERE row_id=r.id) AND NOT EXISTS (SELECT 1 FROM fleet_sheet_files WHERE row_id=r.id) ORDER BY position,id LIMIT %s",(sid,len(values))).fetchall()
                    for r,v in zip(blanks,values):
                        db.execute("UPDATE fleet_sheet_rows SET values_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(v,allow_nan=False),r["id"]))
                    values=values[len(blanks):]
                pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=%s",(sid,)).fetchone()[0]
                if pos+len(values)-1>100000: raise ValueError("Row limit reached")
                self._many(db,"INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(%s,%s,%s,%s)",[(uuid.uuid4().hex,sid,pos+i,json.dumps(v,allow_nan=False)) for i,v in enumerate(values)])
            elif op in ("cell","restore","delete_row"):
                r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=%s AND id=%s",(sid,body.get("row"))).fetchone()
                if not r: raise Missing()
                if type(body.get("revision")) is not int or body.get("revision")!=r["revision"]: raise Conflict()
                if op=="delete_row":
                    if not manager: raise PermissionError("Manager access required")
                    for table in ("fleet_sheet_comments","fleet_sheet_files"):
                        if db.execute("SELECT 1 FROM "+table+" WHERE row_id=%s LIMIT 1",(r["id"],)).fetchone():
                            raise ValueError("This row has linked notes or files. Move or remove them explicitly before deleting.")
                    styles=[dict(x) for x in db.execute("SELECT column_id,style_json FROM fleet_sheet_cell_styles WHERE row_id=%s",(r["id"],))]
                    db.execute("INSERT INTO fleet_sheet_deleted_rows(id,sheet_id,snapshot_json) VALUES(%s,%s,%s) ON CONFLICT(id) DO UPDATE SET snapshot_json=excluded.snapshot_json,deleted_at=excluded.deleted_at WHERE fleet_sheet_deleted_rows.sheet_id=excluded.sheet_id",(r["id"],sid,json.dumps({"row":dict(r),"styles":styles})))
                    db.execute("DELETE FROM fleet_sheet_cell_styles WHERE row_id=%s",(r["id"],))
                    db.execute("DELETE FROM fleet_sheet_rows WHERE id=%s",(r["id"],))
                else:
                    cols=json.loads(s["columns_json"])
                    before=json.loads(r["values_json"])
                    values=dict(before)
                    if op=="restore":
                        values=validated_values(cols,body.get("values"))
                    else:
                        col=next((c for c in cols if c["id"]==body.get("column")),None)
                        if not col: raise ValueError("Unknown column")
                        values[col["id"]]=validate(col,body.get("value"))
                        values=rules_apply(self.settings(db,sid),values)
                    protect_locked(cols,before,values,manager)
                    db.execute("UPDATE fleet_sheet_rows SET values_json=%s,revision=revision+1 WHERE id=%s",(json.dumps(values,allow_nan=False),r["id"]))
            else: raise ValueError("Unknown operation")
            new_cursor=self.audit(db,sid,actor,op,actor_name)
            if op in ("cell","restore"):
                return {"ok":True,"revision":r["revision"]+1,"cursor":new_cursor,"values":display_values(json.loads(s["columns_json"]),values),"stored_values":values,"before":before}
            if op in ("paste","restore_rows"):
                return {"ok":True,"cursor":new_cursor,"undo_rows":restored}
            if op=="move_row":
                return {"ok":True,"cursor":new_cursor,"inverse":inverse}
            if op=="reorder_column":
                return {"ok":True,"cursor":new_cursor,"inverse":inverse,"revision":s["revision"]+1}
            if op=="style":
                return {"ok":True,"revision":r["revision"]+1,"cursor":new_cursor,"style":st}
            return {"ok":True,"cursor":new_cursor}
