"""Independent fleet sheets in the existing Kurtex SQLite database."""
import json
import math
import uuid
import threading
from backend.storage.db import db_path_for
from datetime import date
from backend.storage.db import read_conn, write_tx

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS fleet_sheets (id TEXT PRIMARY KEY, name TEXT NOT NULL, columns_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_rows (id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL REFERENCES fleet_sheets(id), position INTEGER NOT NULL, values_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1)",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_rows ON fleet_sheet_rows(sheet_id, position, id)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_audit (id INTEGER PRIMARY KEY, sheet_id TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_audit ON fleet_sheet_audit(sheet_id,id DESC)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_settings (sheet_id TEXT PRIMARY KEY REFERENCES fleet_sheets(id), data_json TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_comments (id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL, row_id TEXT NOT NULL REFERENCES fleet_sheet_rows(id) ON DELETE CASCADE, actor TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_comments ON fleet_sheet_comments(sheet_id,row_id,created_at)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_files (id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL, row_id TEXT NOT NULL REFERENCES fleet_sheet_rows(id) ON DELETE CASCADE, actor TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, data BLOB NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_files ON fleet_sheet_files(sheet_id,row_id)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_presence (sheet_id TEXT NOT NULL REFERENCES fleet_sheets(id), actor TEXT NOT NULL, name TEXT NOT NULL, seen INTEGER NOT NULL, PRIMARY KEY(sheet_id,actor))",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_presence_seen ON fleet_sheet_presence(seen)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_summary_fields (sheet_id TEXT PRIMARY KEY REFERENCES fleet_sheets(id), fields_json TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_notes (id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL REFERENCES fleet_sheets(id), actor TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_cell_styles (row_id TEXT NOT NULL REFERENCES fleet_sheet_rows(id) ON DELETE CASCADE, column_id TEXT NOT NULL, style_json TEXT NOT NULL, PRIMARY KEY(row_id,column_id))"
)
class Conflict(Exception): pass
class Missing(Exception): pass

_ready=set()
_lock=threading.Lock()
def init():
    path=str(db_path_for().resolve())
    if path in _ready: return
    with _lock:
        if path in _ready: return
        with write_tx() as db:
            for sql in SCHEMA: db.execute(sql)
            if not any(row[1]=='kind' for row in db.execute('PRAGMA table_info(fleet_sheet_files)')):
                db.execute("ALTER TABLE fleet_sheet_files ADD COLUMN kind TEXT NOT NULL DEFAULT 'attachment'")
            if not db.execute("SELECT 1 FROM meta WHERE key=?",("fleet_sheets_seed_50_v1",)).fetchone():
                for r in db.execute("SELECT id FROM fleet_sheets WHERE archived=0").fetchall():
                    sid=r["id"]
                    count=db.execute("SELECT COUNT(*) FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]
                    if count<50: append_blank_rows(db,sid,50-count)
                db.execute("INSERT INTO meta(key,value) VALUES(?,?)",("fleet_sheets_seed_50_v1","1"))
            if not db.execute("SELECT 1 FROM meta WHERE key='fleet_sheets_remove_empty_defaults_v1'").fetchone():
                for r in db.execute("SELECT id,columns_json FROM fleet_sheets WHERE archived=0").fetchall():
                    cols=json.loads(r["columns_json"])
                    expected=[("Trailer No","text"),("Driver","text"),("ETA","date"),("Arrived","checkbox"),("Done","checkbox")]
                    if [(c.get("name"),c.get("type")) for c in cols]!=expected or any(set(c)!={"id","name","type"} for c in cols): continue
                    sid=r["id"]
                    if db.execute("SELECT 1 FROM fleet_sheet_rows WHERE sheet_id=? AND values_json!='{}' LIMIT 1",(sid,)).fetchone(): continue
                    if db.execute("SELECT 1 FROM fleet_sheet_cell_styles st JOIN fleet_sheet_rows rr ON rr.id=st.row_id WHERE rr.sheet_id=? LIMIT 1",(sid,)).fetchone(): continue
                    if db.execute("SELECT 1 FROM fleet_sheet_settings WHERE sheet_id=?",(sid,)).fetchone(): continue
                    db.execute("UPDATE fleet_sheets SET columns_json='[]',revision=revision+1 WHERE id=?",(sid,))
                    db.execute("INSERT INTO fleet_sheet_audit(sheet_id,actor,action) VALUES(?,?,'remove_empty_defaults')",(sid,"system"))
                db.execute("INSERT INTO meta(key,value) VALUES('fleet_sheets_remove_empty_defaults_v1','1')")
        _ready.add(path)

def append_blank_rows(db,sid,count):
    pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]
    if pos+count-1>100000: raise ValueError("Row limit reached")
    db.executemany("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(?,?,?,?)",[(uuid.uuid4().hex,sid,pos+i,"{}") for i in range(count)])

def columns():
    return []

def clean_name(value):
    if not isinstance(value,str) or not value.strip() or len(value.strip()) > 100:
        raise ValueError("Name must contain 1–100 characters")
    return value.strip()

def sheet(db, sid):
    s = db.execute("SELECT * FROM fleet_sheets WHERE id=? AND archived=0",(sid,)).fetchone()
    if not s: raise Missing()
    return s

def meta(s):
    return {"id":s["id"],"name":s["name"],"columns":json.loads(s["columns_json"]),"revision":s["revision"],"created_by":s["created_by"]}

def audit(db,sid,actor,action):
    db.execute("INSERT INTO fleet_sheet_audit(sheet_id,actor,action) VALUES(?,?,?)",(sid,actor,action))

def list_sheets():
    init()
    with read_conn() as db:
        return [meta(s) for s in db.execute("SELECT * FROM fleet_sheets WHERE archived=0 ORDER BY name,id")]

def create(name,actor):
    init()
    sid=uuid.uuid4().hex
    with write_tx() as db:
        db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by) VALUES(?,?,?,?)",(sid,clean_name(name),json.dumps(columns()),actor))
        append_blank_rows(db,sid,50)
        audit(db,sid,actor,"create")
    return sid

def settings(db,sid):
    r=db.execute("SELECT data_json FROM fleet_sheet_settings WHERE sheet_id=?",(sid,)).fetchone()
    return json.loads(r[0]) if r else {"views":[],"rules":[]}

def formula_value(c,values):
    f=c["formula"]
    a,b=values.get(f["a"]),values.get(f["b"])
    op=f["op"]
    if op=="count": return int(a is not None)+int(b is not None)
    if op=="if": return b if a is True else 0
    if op=="sum": return (a or 0)+(b or 0)
    if a is None or b is None: return None
    if op=="add": result=a+b
    elif op=="subtract": result=a-b
    elif op=="multiply": result=a*b
    elif op=="divide": result=a/b if b else None
    else: return None
    return result if result is None or math.isfinite(result) else None

def display_values(cols,values):
    values=dict(values)
    for c in cols:
        if c["type"]=="formula": values[c["id"]]=formula_value(c,values)
    return values

def detail(sid,offset,limit,q="",sort="",direction="asc",filter_col=""):
    init()
    with read_conn() as db:
        db.execute("BEGIN")
        s=sheet(db,sid)
        cols=json.loads(s["columns_json"])
        where="sheet_id=?"
        args=[sid]
        if q:
            if filter_col:
                if not any(c["id"]==filter_col and c["type"]!="formula" for c in cols): raise ValueError("Invalid filter column")
                where+=" AND instr(lower(CAST(json_extract(values_json,'$.' || ?) AS TEXT)),lower(?))>0"
                args.extend([filter_col,q[:200]])
            else:
                where+=" AND EXISTS (SELECT 1 FROM json_each(values_json) WHERE instr(lower(CAST(value AS TEXT)),lower(?))>0)"
                args.append(q[:200])
        order="position,id"
        col=next((c for c in cols if c["id"]==sort),None)
        if col and col["type"]!="formula":
            order="json_extract(values_json, '$.' || ?) "+("DESC" if direction=="desc" else "ASC")+",position,id"
            order_args=[col["id"]]
        else: order_args=[]
        rows=db.execute("SELECT * FROM fleet_sheet_rows WHERE "+where+" ORDER BY "+order+" LIMIT ? OFFSET ?",(*args,*order_args,limit,offset)).fetchall()
        total=db.execute("SELECT COUNT(*) FROM fleet_sheet_rows WHERE "+where,args).fetchone()[0]
        cursor=db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=?",(sid,)).fetchone()[0]
        styles={}
        if rows:
            ids=[r["id"] for r in rows]
            for st in db.execute("SELECT row_id,column_id,style_json FROM fleet_sheet_cell_styles WHERE row_id IN ("+",".join("?" for _ in ids)+")",ids):
                styles.setdefault(st["row_id"],{})[st["column_id"]]=json.loads(st["style_json"])
        return {"sheet":meta(s),"rows":[{"id":r["id"],"revision":r["revision"],"values":display_values(cols,json.loads(r["values_json"])),"stored_values":json.loads(r["values_json"]),"styles":styles.get(r["id"],{})} for r in rows],"total":total,"cursor":cursor,"settings":settings(db,sid)}

def validate(col,v):
    t=col["type"]
    if t=="formula": raise ValueError("Calculated columns are read-only")
    if v is None: return None
    if t=="checkbox" and not isinstance(v,bool): raise ValueError("Expected checkbox")
    if t=="number" and (type(v) not in (int,float) or not math.isfinite(v) or abs(v)>1e100): raise ValueError("Expected finite number")
    if t=="duration" and (type(v) is not int or not 0<=v<=52560000): raise ValueError("Duration must be a nonnegative whole number of minutes")
    if t=="symbols" and (not isinstance(v,str) or v not in ("🟢","🟡","🔴","⚪")): raise ValueError("Invalid status symbol")
    if t in ("text","date","select","case") and (not isinstance(v,str) or len(v)>10000): raise ValueError("Invalid text")
    if t=="date": date.fromisoformat(v)
    if t=="case":
        if not v or len(v)>128 or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in v): raise ValueError("Invalid case ID")
    if t=="select" and v not in col.get("options",[]): raise ValueError("Invalid option")
    return v

def validated_values(cols, values):
    if not isinstance(values,dict): raise ValueError("Invalid row")
    lookup={c["id"]:c for c in cols}
    if any(k not in lookup for k in values): raise ValueError("Unknown column")
    return {k:validate(lookup[k],v) for k,v in values.items()}

def rules_apply(config,values):
    for rule in config.get("rules",[]):
        if values.get(rule["source"]) is True: values[rule["target"]]=True
    return values

def clean_style(style):
    if not isinstance(style,dict): raise ValueError("Invalid cell style")
    allowed={"color":("default","red","green","blue","amber"),"fill":("default","red","green","blue","amber"),"align":("left","center","right"),"font":("Inter","Arial","Georgia","monospace"),"number_format":("default","currency","percent")}
    out={}
    for k,choices in allowed.items():
        if k in style:
            if style[k] not in choices: raise ValueError("Invalid "+k)
            out[k]=style[k]
    for k in ("bold","italic","underline","strike","wrap"):
        if k in style:
            if type(style[k]) is not bool: raise ValueError("Invalid "+k)
            out[k]=style[k]
    for k,lo,hi in (("size",10,20),("decimals",0,4)):
        if k in style:
            if type(style[k]) is not int or not lo<=style[k]<=hi: raise ValueError("Invalid "+k)
            out[k]=style[k]
    return out

def column_dependencies(cols,cfg,cid):
    return any(c.get("type")=="formula" and cid in (c["formula"]["a"],c["formula"]["b"]) for c in cols) or any(cid in (r["source"],r["target"]) for r in cfg.get("rules",[]))

def protect_locked(cols,before,after,manager):
    if manager: return
    for c in cols:
        if c.get("locked") and before.get(c["id"])!=after.get(c["id"]): raise PermissionError("Column is locked")

def mutate(sid,body,actor,manager):
    init()
    op=body.get("op")
    if not isinstance(op,str): raise ValueError("Invalid operation")
    if op in ("cell","restore","delete_row","style","insert_row") and not isinstance(body.get("row"),str): raise ValueError("Invalid row ID")
    with write_tx() as db:
        s=sheet(db,sid)
        if op in ("rename","column","archive","format","settings","reorder_column","resize_column","column_properties","delete_column"):
            if not manager: raise PermissionError("Manager access required")
            if type(body.get("revision")) is not int or body.get("revision")!=s["revision"]: raise Conflict()
            if op=="rename":
                db.execute("UPDATE fleet_sheets SET name=?,revision=revision+1 WHERE id=?",(clean_name(body.get("name")),sid))
            elif op=="archive":
                db.execute("UPDATE fleet_sheets SET archived=1,revision=revision+1 WHERE id=?",(sid,))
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
                db.execute("INSERT INTO fleet_sheet_settings(sheet_id,data_json) VALUES(?,?) ON CONFLICT(sheet_id) DO UPDATE SET data_json=excluded.data_json",(sid,json.dumps({"views":views,"rules":rules})))
                db.execute("UPDATE fleet_sheets SET revision=revision+1 WHERE id=?",(sid,))
            elif op in ("column_properties","delete_column"):
                cols=json.loads(s["columns_json"])
                cid=body.get("column")
                c=next((c for c in cols if c["id"]==cid),None)
                if not c: raise ValueError("Unknown column")
                cfg=settings(db,sid)
                if op=="delete_column":
                    if column_dependencies(cols,cfg,cid): raise ValueError("Remove dependent formulas or automation rules first")
                    fields=db.execute("SELECT fields_json FROM fleet_sheet_summary_fields WHERE sheet_id=?",(sid,)).fetchone()
                    if fields and any(f.get("column")==cid for f in json.loads(fields[0])): raise ValueError("Remove dependent summary fields first")
                    cols=[x for x in cols if x["id"]!=cid]
                    db.execute("UPDATE fleet_sheet_rows SET values_json=json_remove(values_json,'$.' || ?),revision=revision+1 WHERE sheet_id=? AND EXISTS (SELECT 1 FROM json_each(values_json) WHERE key=?)",(cid,sid,cid))
                    db.execute("DELETE FROM fleet_sheet_cell_styles WHERE column_id=? AND row_id IN (SELECT id FROM fleet_sheet_rows WHERE sheet_id=?)",(cid,sid))
                    for v in cfg.get("views",[]):
                        if v.get("sort")==cid: v["sort"]=""
                        if v.get("filter_col")==cid: v["filter_col"]=""; v["q"]=""
                    db.execute("INSERT INTO fleet_sheet_settings(sheet_id,data_json) VALUES(?,?) ON CONFLICT(sheet_id) DO UPDATE SET data_json=excluded.data_json",(sid,json.dumps(cfg)))
                else:
                    if "name" in body: c["name"]=clean_name(body["name"])
                    if "description" in body:
                        desc=body["description"]
                        if not isinstance(desc,str) or len(desc)>1000: raise ValueError("Description limit is 1000 characters")
                        c["description"]=desc.strip()
                    if "locked" in body:
                        if type(body["locked"]) is not bool: raise ValueError("Invalid lock")
                        c["locked"]=body["locked"]
                    if "type" in body and body["type"]!=c["type"]:
                        kind=body["type"]
                        if kind not in ("text","number","date","checkbox","select","case","duration","symbols") or c["type"]=="formula" or column_dependencies(cols,cfg,cid): raise ValueError("Cannot change this column type")
                        fields=db.execute("SELECT fields_json FROM fleet_sheet_summary_fields WHERE sheet_id=?",(sid,)).fetchone()
                        if fields and any(f.get("column")==cid for f in json.loads(fields[0])): raise ValueError("Remove dependent summary fields first")
                        if db.execute("SELECT 1 FROM fleet_sheet_rows WHERE sheet_id=? AND json_extract(values_json,'$.' || ?) IS NOT NULL LIMIT 1",(sid,cid)).fetchone(): raise ValueError("Clear existing values before changing column type")
                        c["type"]=kind
                        c.pop("options",None)
                    if "options" in body and c["type"]=="select":
                        opts=body["options"]
                        if not isinstance(opts,list) or not 1<=len(opts)<=50: raise ValueError("1–50 options required")
                        opts=list(dict.fromkeys(clean_name(v) for v in opts))
                        for row in db.execute("SELECT DISTINCT json_extract(values_json,'$.' || ?) AS v FROM fleet_sheet_rows WHERE sheet_id=?",(cid,sid)):
                            if row["v"] is not None and row["v"] not in opts: raise ValueError("An existing value uses a removed option")
                        c["options"]=opts
                    if c["type"]=="select" and not c.get("options"): raise ValueError("Dropdown requires options")
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
            elif op=="resize_column":
                cols=json.loads(s["columns_json"])
                c=next((c for c in cols if c["id"]==body.get("column")),None)
                w=body.get("width")
                if not c or type(w) is not int or not 75<=w<=600: raise ValueError("Invalid width")
                c["width"]=w
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
            elif op=="reorder_column":
                cols=json.loads(s["columns_json"])
                target=next((i for i,c in enumerate(cols) if c["id"]==body.get("column")),None)
                delta=body.get("delta")
                if target is None or type(delta) is not int or delta not in (-1,1): raise ValueError("Invalid column move")
                dest=target+delta
                if not 0<=dest<len(cols): raise ValueError("Column is already at the edge")
                cols[target],cols[dest]=cols[dest],cols[target]
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
            elif op=="format":
                cols=json.loads(s["columns_json"])
                c=next((c for c in cols if c["id"]==body.get("column")),None)
                if not c: raise ValueError("Unknown column")
                c["name"]=clean_name(body.get("name",c["name"]))
                fmt=body.get("format",{})
                if not isinstance(fmt,dict): raise ValueError("Invalid format")
                color=fmt.get("color","default")
                align=fmt.get("align","left")
                if color not in ("default","red","green","blue","amber") or align not in ("left","center","right"): raise ValueError("Invalid format")
                c["format"]={"color":color,"align":align,"bold":fmt.get("bold") is True,"highlight":fmt.get("highlight") is True}
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
            else:
                cols=json.loads(s["columns_json"])
                kind=body.get("type")
                if kind not in ("text","number","date","checkbox","select","formula","case","duration","symbols") or len(cols)>=100: raise ValueError("Invalid column type or column limit reached")
                col={"id":uuid.uuid4().hex,"name":clean_name(body.get("name")),"type":kind}
                desc=body.get("description","")
                if not isinstance(desc,str) or len(desc)>1000: raise ValueError("Description limit is 1000 characters")
                if desc.strip(): col["description"]=desc.strip()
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
                if kind=="select":
                    opts=body.get("options")
                    if not isinstance(opts,list) or not 1<=len(opts)<=50: raise ValueError("1–50 options required")
                    col["options"]=list(dict.fromkeys(clean_name(v) for v in opts))
                anchor=body.get("before") or body.get("after")
                if anchor is None: cols.append(col)
                else:
                    index=next((i for i,c in enumerate(cols) if c["id"]==anchor),None)
                    if index is None: raise ValueError("Unknown column")
                    cols.insert(index if body.get("before") else index+1,col)
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
        elif op=="add_rows":
            n=body.get("count",50)
            if type(n) is not int or not 1<=n<=500: raise ValueError("Add 1–500 rows")
            append_blank_rows(db,sid,n)
        elif op=="insert_row":
            r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,body.get("row"))).fetchone()
            if not r: raise Missing()
            if r["revision"]!=body.get("revision"): raise Conflict()
            pos=r["position"]+(1 if body.get("below") is True else 0)
            if db.execute("SELECT COALESCE(MAX(position),0) FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]>=100000: raise ValueError("Row limit reached")
            db.execute("UPDATE fleet_sheet_rows SET position=position+1 WHERE sheet_id=? AND position>=?",(sid,pos))
            db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(?,?,?,?)",(uuid.uuid4().hex,sid,pos,"{}"))
        elif op=="style":
            r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,body.get("row"))).fetchone()
            if not r: raise Missing()
            if type(body.get("revision")) is not int or r["revision"]!=body["revision"]: raise Conflict()
            col=body.get("column")
            target=next((c for c in json.loads(s["columns_json"]) if c["id"]==col),None)
            if not target: raise ValueError("Unknown column")
            if target.get("locked") and not manager: raise PermissionError("Column is locked")
            st=clean_style(body.get("style"))
            if st:
                db.execute("INSERT INTO fleet_sheet_cell_styles(row_id,column_id,style_json) VALUES(?,?,?) ON CONFLICT(row_id,column_id) DO UPDATE SET style_json=excluded.style_json",(r["id"],col,json.dumps(st)))
            else: db.execute("DELETE FROM fleet_sheet_cell_styles WHERE row_id=? AND column_id=?",(r["id"],col))
            db.execute("UPDATE fleet_sheet_rows SET revision=revision+1 WHERE id=?",(r["id"],))
        elif op=="paste":
            edits=body.get("edits")
            if not isinstance(edits,list) or not 1<=len(edits)<=1000: raise ValueError("Paste 1–1000 cells at a time")
            cols=json.loads(s["columns_json"]); lookup={c["id"]:c for c in cols}; grouped={}
            for e in edits:
                if not isinstance(e,dict) or not isinstance(e.get("row"),str) or not isinstance(e.get("column"),str) or e["column"] not in lookup: raise ValueError("Invalid cell")
                rid=e["row"]
                if rid not in grouped:
                    r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,rid)).fetchone()
                    if not r: raise Missing()
                    original=json.loads(r["values_json"]); grouped[rid]=(r["revision"],dict(original),original)
                rev,vals,_=grouped[rid]
                if type(e.get("revision")) is not int or rev!=e["revision"]: raise Conflict()
                vals[e["column"]]=validate(lookup[e["column"]],e.get("value"))
            cfg=settings(db,sid)
            for rid,(_,vals,original) in grouped.items():
                vals=rules_apply(cfg,vals)
                protect_locked(cols,original,vals,manager)
                db.execute("UPDATE fleet_sheet_rows SET values_json=?,revision=revision+1 WHERE id=?",(json.dumps(vals,allow_nan=False),rid))
        elif op in ("row","import"):
            cols=json.loads(s["columns_json"])
            incoming=body.get("rows") if op=="import" else [body.get("values",{})]
            if not isinstance(incoming,list) or not 1<=len(incoming)<=2000: raise ValueError("Import 1–2000 rows at a time")
            config=settings(db,sid)
            values=[rules_apply(config,validated_values(cols,v)) for v in incoming]
            for v in values: protect_locked(cols,{},v,manager)
            if op=="import" or (op=="row" and body.get("values")):
                blanks=db.execute("SELECT id FROM fleet_sheet_rows r WHERE sheet_id=? AND values_json='{}' AND revision=1 AND NOT EXISTS (SELECT 1 FROM fleet_sheet_comments WHERE row_id=r.id) AND NOT EXISTS (SELECT 1 FROM fleet_sheet_files WHERE row_id=r.id) ORDER BY position,id LIMIT ?",(sid,len(values))).fetchall()
                for r,v in zip(blanks,values):
                    db.execute("UPDATE fleet_sheet_rows SET values_json=?,revision=revision+1 WHERE id=?",(json.dumps(v,allow_nan=False),r["id"]))
                values=values[len(blanks):]
            pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]
            if pos+len(values)-1>100000: raise ValueError("Row limit reached")
            db.executemany("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(?,?,?,?)",[(uuid.uuid4().hex,sid,pos+i,json.dumps(v,allow_nan=False)) for i,v in enumerate(values)])
        elif op in ("cell","restore","delete_row"):
            r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,body.get("row"))).fetchone()
            if not r: raise Missing()
            if type(body.get("revision")) is not int or body.get("revision")!=r["revision"]: raise Conflict()
            if op=="delete_row":
                if not manager: raise PermissionError("Manager access required")
                db.execute("DELETE FROM fleet_sheet_rows WHERE id=?",(r["id"],))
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
                    values=rules_apply(settings(db,sid),values)
                protect_locked(cols,before,values,manager)
                db.execute("UPDATE fleet_sheet_rows SET values_json=?,revision=revision+1 WHERE id=?",(json.dumps(values,allow_nan=False),r["id"]))
        else: raise ValueError("Unknown operation")
        audit(db,sid,actor,op)
        return {"ok":True,"revision":r["revision"]+1,"values":display_values(json.loads(s["columns_json"]),values),"stored_values":values,"before":before} if op in ("cell","restore") else {"ok":True}

def events(sid,after=0):
    init()
    with read_conn() as db:
        sheet(db,sid)
        cursor=db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=?",(sid,)).fetchone()[0]
        rows=db.execute("SELECT id,actor,action,created_at FROM fleet_sheet_audit WHERE sheet_id=? AND id>? ORDER BY id DESC LIMIT 100",(sid,after)).fetchall()
        return {"cursor":cursor,"events":[dict(r) for r in rows]}

def row_exists(db,sid,rid):
    sheet(db,sid)
    if not db.execute("SELECT 1 FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,rid)).fetchone(): raise Missing()

def row_details(sid,rid):
    init()
    with read_conn() as db:
        row_exists(db,sid,rid)
        comments=db.execute("SELECT id,actor,message,created_at FROM fleet_sheet_comments WHERE sheet_id=? AND row_id=? ORDER BY created_at DESC LIMIT 200",(sid,rid)).fetchall()
        files=db.execute("SELECT id,actor,name,size,created_at,kind FROM fleet_sheet_files WHERE sheet_id=? AND row_id=? ORDER BY created_at DESC",(sid,rid)).fetchall()
        return {"comments":[dict(r) for r in comments],"files":[dict(r) for r in files]}

def add_comment(sid,rid,actor,message):
    if not isinstance(message,str) or not message.strip() or len(message)>4000: raise ValueError("Comment must contain 1–4000 characters")
    init()
    with write_tx() as db:
        row_exists(db,sid,rid)
        db.execute("INSERT INTO fleet_sheet_comments(id,sheet_id,row_id,actor,message) VALUES(?,?,?,?,?)",(uuid.uuid4().hex,sid,rid,actor,message.strip()))
        audit(db,sid,actor,"comment")

def add_file(sid,rid,actor,name,data,kind="attachment"):
    if kind not in ("attachment","invoice"): raise ValueError("Invalid file category")
    name=clean_name(name)
    if not data or len(data)>2*1024*1024: raise ValueError("File limit is 2 MiB")
    init()
    with write_tx() as db:
        row_exists(db,sid,rid)
        used=db.execute("SELECT COALESCE(SUM(size),0) FROM fleet_sheet_files WHERE sheet_id=?",(sid,)).fetchone()[0]
        if used+len(data)>50*1024*1024: raise ValueError("Sheet attachment limit is 50 MiB")
        db.execute("INSERT INTO fleet_sheet_files(id,sheet_id,row_id,actor,name,size,data,kind) VALUES(?,?,?,?,?,?,?,?)",(uuid.uuid4().hex,sid,rid,actor,name,len(data),data,kind))
        audit(db,sid,actor,kind)

def get_file(sid,rid,fid):
    init()
    with read_conn() as db:
        row_exists(db,sid,rid)
        r=db.execute("SELECT name,data FROM fleet_sheet_files WHERE sheet_id=? AND row_id=? AND id=?",(sid,rid,fid)).fetchone()
        if not r: raise Missing()
        return r["name"],r["data"]

def summary(sid):
    init()
    with read_conn() as db:
        s=sheet(db,sid)
        cols=json.loads(s["columns_json"])
        result=[]
        for c in cols:
            if c["type"] not in ("number","checkbox","duration"): continue
            path="$."+c["id"]
            r=db.execute("SELECT COUNT(json_extract(values_json,?)),SUM(json_extract(values_json,?)),AVG(json_extract(values_json,?)) FROM fleet_sheet_rows WHERE sheet_id=?",(path,path,path,sid)).fetchone()
            result.append({"name":c["name"],"type":c["type"],"count":r[0],"sum":r[1] or 0,"avg":r[2]})
        return result

def export_rows(sid):
    init()
    with read_conn() as db:
        db.execute("BEGIN")
        s=sheet(db,sid)
        cols=json.loads(s["columns_json"])
        rows=db.execute("SELECT values_json FROM fleet_sheet_rows WHERE sheet_id=? ORDER BY position,id LIMIT 20001",(sid,)).fetchall()
        if len(rows)>20000: raise ValueError("Export limit is 20,000 rows")
        return cols,[display_values(cols,json.loads(r[0])) for r in rows]

def sync_cursor(sid):
    init()
    with read_conn() as db:
        sheet(db,sid)
        return db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=?",(sid,)).fetchone()[0]

def heartbeat(sid,actor,name):
    import time
    init()
    now=int(time.time())
    with write_tx() as db:
        sheet(db,sid)
        db.execute("DELETE FROM fleet_sheet_presence WHERE seen<?",(now-60,))
        db.execute("INSERT INTO fleet_sheet_presence(sheet_id,actor,name,seen) VALUES(?,?,?,?) ON CONFLICT(sheet_id,actor) DO UPDATE SET name=excluded.name,seen=excluded.seen",(sid,actor,str(name or actor)[:100],now))
        return [dict(r) for r in db.execute("SELECT actor,name FROM fleet_sheet_presence WHERE sheet_id=? AND seen>=? ORDER BY name,actor LIMIT 100",(sid,now-45))]

def sheet_notes(sid):
    init()
    with read_conn() as db:
        sheet(db,sid)
        return [dict(r) for r in db.execute("SELECT id,actor,message,created_at FROM fleet_sheet_notes WHERE sheet_id=? ORDER BY created_at DESC,id DESC LIMIT 200",(sid,))]

def add_sheet_note(sid,actor,message):
    if not isinstance(message,str) or not message.strip() or len(message)>4000: raise ValueError("Note must contain 1–4000 characters")
    init()
    with write_tx() as db:
        sheet(db,sid)
        db.execute("INSERT INTO fleet_sheet_notes(id,sheet_id,actor,message) VALUES(?,?,?,?)",(uuid.uuid4().hex,sid,actor,message.strip()))
        audit(db,sid,actor,"sheet_note")

def save_summary_fields(sid,body,actor):
    init()
    with write_tx() as db:
        sh=sheet(db,sid)
        if type(body.get("revision")) is not int or body["revision"]!=sh["revision"]: raise Conflict()
        fields=body.get("fields")
        if not isinstance(fields,list) or len(fields)>50: raise ValueError("Summary supports up to 50 fields")
        cols={c["id"]:c for c in json.loads(sh["columns_json"])}
        clean=[]; ids=set()
        for f in fields:
            if not isinstance(f,dict): raise ValueError("Invalid summary field")
            fid=f.get("id")
            if not isinstance(fid,str) or not fid or len(fid)>64 or fid in ids: raise ValueError("Invalid summary field ID")
            ids.add(fid)
            mode=f.get("mode")
            item={"id":fid,"name":clean_name(f.get("name")),"mode":mode}
            if mode=="text":
                val=f.get("value","")
                if not isinstance(val,str) or len(val)>4000: raise ValueError("Invalid summary text")
                item["value"]=val
            elif mode in ("count","sum","avg","checked"):
                cid=f.get("column")
                col=cols.get(cid) if isinstance(cid,str) else None
                if not col or col["type"]=="formula": raise ValueError("Select a source column")
                if mode in ("sum","avg") and col["type"] not in ("number","duration"): raise ValueError("Select a numeric column")
                if mode=="checked" and col["type"]!="checkbox": raise ValueError("Select a checkbox column")
                item["column"]=cid
            else: raise ValueError("Unknown summary field type")
            clean.append(item)
        db.execute("INSERT INTO fleet_sheet_summary_fields(sheet_id,fields_json) VALUES(?,?) ON CONFLICT(sheet_id) DO UPDATE SET fields_json=excluded.fields_json",(sid,json.dumps(clean)))
        db.execute("UPDATE fleet_sheets SET revision=revision+1 WHERE id=?",(sid,))
        audit(db,sid,actor,"summary_fields")

def summary_fields(sid):
    init()
    with read_conn() as db:
        db.execute("BEGIN")
        sh=sheet(db,sid)
        row=db.execute("SELECT fields_json FROM fleet_sheet_summary_fields WHERE sheet_id=?",(sid,)).fetchone()
        fields=json.loads(row[0]) if row else []
        for f in fields:
            mode=f["mode"]
            if mode=="text": f["result"]=f["value"]; continue
            path="$."+f["column"]
            if mode=="checked":
                f["result"]=db.execute("SELECT COUNT(*) FROM fleet_sheet_rows WHERE sheet_id=? AND json_type(values_json,?)='true'",(sid,path)).fetchone()[0]
            else:
                fn={"count":"COUNT","sum":"SUM","avg":"AVG"}[mode]
                val=db.execute("SELECT "+fn+"(json_extract(values_json,?)) FROM fleet_sheet_rows WHERE sheet_id=?",(path,sid)).fetchone()[0]
                f["result"]=val if val is not None else (0 if mode=="sum" else None)
        return {"revision":sh["revision"],"fields":fields}
