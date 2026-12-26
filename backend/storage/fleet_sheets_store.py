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
    "CREATE TABLE IF NOT EXISTS fleet_sheet_sheet_files (id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL REFERENCES fleet_sheets(id), actor TEXT NOT NULL, actor_name TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, size INTEGER NOT NULL, data BLOB NOT NULL, kind TEXT NOT NULL DEFAULT 'attachment', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_sheet_files ON fleet_sheet_sheet_files(sheet_id,created_at DESC)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_presence (sheet_id TEXT NOT NULL REFERENCES fleet_sheets(id), actor TEXT NOT NULL, name TEXT NOT NULL, seen INTEGER NOT NULL, PRIMARY KEY(sheet_id,actor))",
    "CREATE INDEX IF NOT EXISTS idx_fleet_sheet_presence_seen ON fleet_sheet_presence(seen)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_summary_fields (sheet_id TEXT PRIMARY KEY REFERENCES fleet_sheets(id), fields_json TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_notes (id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL REFERENCES fleet_sheets(id), actor TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
    "CREATE TABLE IF NOT EXISTS fleet_sheet_cell_styles (row_id TEXT NOT NULL REFERENCES fleet_sheet_rows(id) ON DELETE CASCADE, column_id TEXT NOT NULL, style_json TEXT NOT NULL, PRIMARY KEY(row_id,column_id))"
)
from backend.core.fleet_sheet_rules import (
    ALLOWED_COLORS, ALLOWED_FONTS, COLUMN_TYPES, MUTABLE_COLUMN_TYPES,
    SYMBOL_SETS, ACCESS_LEVELS, SHEET_FILE_LIMIT, Conflict, Missing,
    owner_id, columns, clean_name, meta, clean_access, _access_from_settings, formula_value, display_values, clean_option_colors, validate, validated_values, rules_apply, clean_style, clean_column_format, column_dependencies, protect_locked
)

FOLDER_LEVELS=("none","read","edit","create","manage")
FOLDER_SHEET_LEVEL={"none":"none","read":"read","edit":"full","create":"full","manage":"full"}
SHEET_LEVEL_RANK={"none":0,"read":1,"limited":2,"full":3,"admin":4}

_ready=set()
_lock=threading.Lock()
def init():
    path=str(db_path_for().resolve())
    if path in _ready: return
    with _lock:
        if path in _ready: return
        with write_tx() as db:
            for sql in SCHEMA: db.execute(sql)
            db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_workspace_access (user_id TEXT PRIMARY KEY, granted_by TEXT NOT NULL, granted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_workspace_access_audit (id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, actor_id TEXT NOT NULL, action TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_folders (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_by TEXT NOT NULL, access_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, modified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, revision INTEGER NOT NULL DEFAULT 1)")
            if not any(row[1]=="description" for row in db.execute("PRAGMA table_info(fleet_sheet_folders)")):
                db.execute("ALTER TABLE fleet_sheet_folders ADD COLUMN description TEXT NOT NULL DEFAULT ''")
            if not any(row[1]=="folder_id" for row in db.execute("PRAGMA table_info(fleet_sheets)")):
                db.execute("ALTER TABLE fleet_sheets ADD COLUMN folder_id TEXT REFERENCES fleet_sheet_folders(id)")
            for tbl in ("fleet_sheets","fleet_sheet_folders"):
                if not any(row[1]=="owner_id" for row in db.execute(f"PRAGMA table_info({tbl})")):
                    db.execute(f"ALTER TABLE {tbl} ADD COLUMN owner_id TEXT")
            db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_ownership_audit (id INTEGER PRIMARY KEY, resource_type TEXT NOT NULL, resource_id TEXT NOT NULL, previous_owner TEXT NOT NULL, new_owner TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_fleet_sheets_folder ON fleet_sheets(folder_id,archived)")
            if not any(row[1]=='kind' for row in db.execute('PRAGMA table_info(fleet_sheet_files)')):
                db.execute("ALTER TABLE fleet_sheet_files ADD COLUMN kind TEXT NOT NULL DEFAULT 'attachment'")
            for tbl in ("fleet_sheet_comments","fleet_sheet_notes","fleet_sheet_files","fleet_sheet_audit"):
                if not any(row[1]=='actor_name' for row in db.execute(f'PRAGMA table_info({tbl})')):
                    db.execute(f"ALTER TABLE {tbl} ADD COLUMN actor_name TEXT NOT NULL DEFAULT ''")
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

def workspace_access_granted(user_id):
    init()
    with read_conn() as db:
        row = db.execute("SELECT 1 FROM fleet_sheet_workspace_access WHERE user_id=?", (str(user_id),)).fetchone()
        return bool(row)


def set_workspace_access(user_id, allowed, actor_id):
    init()
    with write_tx() as db:
        if allowed:
            db.execute("INSERT OR REPLACE INTO fleet_sheet_workspace_access(user_id, granted_by, granted_at) VALUES(?,?,CURRENT_TIMESTAMP)", (str(user_id), str(actor_id)))
        else:
            db.execute("DELETE FROM fleet_sheet_workspace_access WHERE user_id=?", (str(user_id),))
        db.execute("INSERT INTO fleet_sheet_workspace_access_audit(user_id, actor_id, action) VALUES(?,?,?)", (str(user_id), str(actor_id), "grant" if allowed else "revoke"))


def append_blank_rows(db,sid,count):
    pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]
    if pos+count-1>100000: raise ValueError("Row limit reached")
    db.executemany("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(?,?,?,?)",[(uuid.uuid4().hex,sid,pos+i,"{}") for i in range(count)])

def sheet(db, sid):
    s = db.execute("SELECT * FROM fleet_sheets WHERE id=? AND archived=0",(sid,)).fetchone()
    if not s: raise Missing()
    return s

def audit(db,sid,actor,action,actor_name=""):
    cur=db.execute("INSERT INTO fleet_sheet_audit(sheet_id,actor,actor_name,action) VALUES(?,?,?,?)",(sid,actor,str(actor_name or "")[:100],action))
    return cur.lastrowid

def clean_folder_access(raw):
    if not isinstance(raw,dict): raise ValueError("Invalid folder access")
    default=raw.get("default_level","none")
    if default not in ("none","read","edit","create"): raise ValueError("Invalid default folder access")
    members=raw.get("members",{})
    if not isinstance(members,dict) or len(members)>500: raise ValueError("Invalid folder members")
    if any(not isinstance(k,str) or not k.strip() or len(k)>64 or v not in FOLDER_LEVELS for k,v in members.items()):
        raise ValueError("Invalid member access")
    return {"default_level":default,"members":members}

def folder(db,fid):
    row=db.execute("SELECT * FROM fleet_sheet_folders WHERE id=?",(fid,)).fetchone()
    if not row: raise Missing()
    return row

def folder_level(row,actor,manager=False):
    if manager or owner_id(row)==str(actor): return "manage"
    access=clean_folder_access(json.loads(row["access_json"]))
    return access["members"].get(str(actor),access["default_level"])

def require_folder(db,fid,actor,manager,need="read"):
    row=folder(db,fid)
    level=folder_level(row,actor,manager)
    if FOLDER_LEVELS.index(level)<FOLDER_LEVELS.index(need): raise PermissionError("Folder access does not allow this action")
    return row,level

def _sheet_access(db,sh,actor,manager=False):
    if manager: return "admin"
    cfg=_access_from_settings(settings(db,sh["id"]))
    direct=cfg["members"].get(str(actor),cfg["default_level"])
    if not sh["folder_id"]: return direct
    inherited=FOLDER_SHEET_LEVEL[folder_level(folder(db,sh["folder_id"]),actor)]
    return min((direct,inherited),key=SHEET_LEVEL_RANK.get)

def catalog_sheet_meta(db,sh):
    dates=db.execute("SELECT MIN(CASE WHEN action IN ('create','import_new_sheet') THEN created_at END) AS created_at, MAX(created_at) AS modified_at FROM fleet_sheet_audit WHERE sheet_id=?",(sh["id"],)).fetchone()
    return {**meta(sh),"created_at":dates["created_at"],"modified_at":dates["modified_at"]}

def folder_meta(row,level,count=None):
    result={k:row[k] for k in ("id","name","created_by","created_at","modified_at","revision","description")}
    result["access_level"]=level
    result["owner_id"]=owner_id(row)
    if count is not None: result["sheet_count"]=count
    if level=="manage": result["access"]=json.loads(row["access_json"])
    return result

def list_folders(actor,manager=False):
    init()
    with read_conn() as db:
        result=[]
        for row in db.execute("SELECT * FROM fleet_sheet_folders ORDER BY name COLLATE NOCASE,id"):
            level=folder_level(row,actor,manager)
            if level=="none": continue
            count=sum(_sheet_access(db,s,actor,manager)!="none" for s in db.execute("SELECT * FROM fleet_sheets WHERE folder_id=? AND archived=0",(row["id"],)))
            result.append(folder_meta(row,level,count))
        return result

def folder_contents(fid,actor,manager=False):
    """Return only sheets visible to this actor, from a single database snapshot."""
    init()
    with read_conn() as db:
        row,level=require_folder(db,fid,actor,manager,"read")
        visible=[]
        for sh in db.execute("SELECT * FROM fleet_sheets WHERE folder_id=? AND archived=0 ORDER BY name COLLATE NOCASE,id",(fid,)):
            access=_sheet_access(db,sh,actor,manager)
            if access!="none": visible.append({**catalog_sheet_meta(db,sh),"access_level":access})
        return {"folder":folder_meta(row,level,len(visible)),"sheets":visible}

def create_folder(name,actor,access=None):
    init()
    cfg=clean_folder_access(access if access is not None else {"default_level":"none","members":{}})
    fid=uuid.uuid4().hex
    with write_tx() as db:
        db.execute("INSERT INTO fleet_sheet_folders(id,name,created_by,access_json) VALUES(?,?,?,?)",(fid,clean_name(name),str(actor),json.dumps(cfg)))
        return folder_meta(folder(db,fid),"manage",0)

def update_folder(fid,body,actor,manager=False):
    init()
    with write_tx() as db:
        row,_=require_folder(db,fid,actor,manager,"manage")
        if type(body.get("revision")) is not int or body["revision"]!=row["revision"]: raise Conflict()
        name=clean_name(body.get("name",row["name"]))
        cfg=clean_folder_access(body["access"]) if "access" in body else json.loads(row["access_json"])
        description=body.get("description",row["description"])
        if not isinstance(description,str) or len(description)>2000: raise ValueError("Description limit is 2000 characters")
        db.execute("UPDATE fleet_sheet_folders SET name=?,access_json=?,description=?,revision=revision+1,modified_at=CURRENT_TIMESTAMP WHERE id=?",(name,json.dumps(cfg),description.strip(),fid))
        return folder_meta(folder(db,fid),"manage")

def delete_folder(fid,actor,manager=False):
    init()
    with write_tx() as db:
        require_folder(db,fid,actor,manager,"manage")
        if db.execute("SELECT 1 FROM fleet_sheets WHERE folder_id=? AND archived=0",(fid,)).fetchone(): raise ValueError("Move sheets out before deleting this folder")
        db.execute("UPDATE fleet_sheets SET folder_id=NULL WHERE folder_id=? AND archived=1",(fid,))
        db.execute("DELETE FROM fleet_sheet_folders WHERE id=?",(fid,))

def _ownership_resource(db,kind,rid,actor,manager):
    row=folder(db,rid) if kind=="folder" else sheet(db,rid)
    if not manager and owner_id(row)!=str(actor):
        raise PermissionError("Only the current owner or a manager can transfer ownership")
    if kind=="sheet" and _sheet_access(db,row,actor,manager) not in ("full","admin"):
        raise PermissionError("Full sheet access is required to transfer ownership")
    return row

def _eligible_owner(db,kind,row,profile):
    if str(profile["id"])==owner_id(row): return False
    if kind=="folder": return True
    # Never grant access to an otherwise inaccessible sheet or its parent folder.
    elevated=profile.get("role") in ("developer","super_admin","manager","admin")
    return _sheet_access(db,row,str(profile["id"]),elevated) in ("full","admin")

def ownership_options(kind,rid,actor,manager,profiles):
    init()
    with read_conn() as db:
        row=_ownership_resource(db,kind,rid,actor,manager)
        return {"owner_id":owner_id(row),"revision":row["revision"],
                "users":[p for p in profiles if _eligible_owner(db,kind,row,p)]}

def transfer_ownership(kind,rid,actor,manager,target,revision,actor_name=""):
    init()
    with write_tx() as db:
        row=_ownership_resource(db,kind,rid,actor,manager)
        if type(revision) is not int or revision!=row["revision"]: raise Conflict()
        if not _eligible_owner(db,kind,row,target):
            raise ValueError("New owner must be different and have full sheet access")
        previous=owner_id(row)
        new=str(target["id"])
        if kind=="folder":
            db.execute("UPDATE fleet_sheet_folders SET owner_id=?,revision=revision+1,modified_at=CURRENT_TIMESTAMP WHERE id=?",(new,rid))
        else:
            db.execute("UPDATE fleet_sheets SET owner_id=?,revision=revision+1 WHERE id=?",(new,rid))
            audit(db,rid,actor,"transfer_ownership: "+previous+" -> "+new,actor_name)
        db.execute("INSERT INTO fleet_sheet_ownership_audit(resource_type,resource_id,previous_owner,new_owner,actor) VALUES(?,?,?,?,?)",(kind,rid,previous,new,str(actor)))
        return {"owner_id":new,"revision":row["revision"]+1}

def move_sheet(sid,fid,actor,manager=False):
    if not manager: raise PermissionError("Only managers can move existing sheets between folders")
    init()
    with write_tx() as db:
        sh=sheet(db,sid)
        if fid: require_folder(db,fid,actor,manager,"create")
        db.execute("UPDATE fleet_sheets SET folder_id=?,revision=revision+1 WHERE id=?",(fid,sid))
        for affected in (sh["folder_id"],fid):
            if affected: db.execute("UPDATE fleet_sheet_folders SET modified_at=CURRENT_TIMESTAMP WHERE id=?",(affected,))
        audit(db,sid,actor,"move_folder")
        return meta(sheet(db,sid))


FOLDER_LEVELS=("none","read","edit","create","manage")
FOLDER_SHEET_LEVEL={"none":"none","read":"read","edit":"full","create":"full","manage":"full"}
SHEET_LEVEL_RANK={"none":0,"read":1,"limited":2,"full":3,"admin":4}

def clean_folder_access(raw):
    if not isinstance(raw,dict): raise ValueError("Invalid folder access")
    default=raw.get("default_level","none")
    if default not in ("none","read","edit","create"): raise ValueError("Invalid default folder access")
    members=raw.get("members",{})
    if not isinstance(members,dict) or len(members)>500: raise ValueError("Invalid folder members")
    if any(not isinstance(k,str) or not k.strip() or len(k)>64 or v not in FOLDER_LEVELS for k,v in members.items()):
        raise ValueError("Invalid member access")
    return {"default_level":default,"members":members}

def folder(db,fid):
    row=db.execute("SELECT * FROM fleet_sheet_folders WHERE id=?",(fid,)).fetchone()
    if not row: raise Missing()
    return row

def folder_level(row,actor,manager=False):
    if manager or owner_id(row)==str(actor): return "manage"
    access=clean_folder_access(json.loads(row["access_json"]))
    return access["members"].get(str(actor),access["default_level"])

def require_folder(db,fid,actor,manager,need="read"):
    row=folder(db,fid)
    level=folder_level(row,actor,manager)
    if FOLDER_LEVELS.index(level)<FOLDER_LEVELS.index(need): raise PermissionError("Folder access does not allow this action")
    return row,level

def _sheet_access(db,sh,actor,manager=False):
    if manager: return "admin"
    cfg=_access_from_settings(settings(db,sh["id"]))
    direct=cfg["members"].get(str(actor),cfg["default_level"])
    if not sh["folder_id"]: return direct
    inherited=FOLDER_SHEET_LEVEL[folder_level(folder(db,sh["folder_id"]),actor)]
    return min((direct,inherited),key=SHEET_LEVEL_RANK.get)

def catalog_sheet_meta(db,sh):
    dates=db.execute("SELECT MIN(CASE WHEN action IN ('create','import_new_sheet') THEN created_at END) AS created_at, MAX(created_at) AS modified_at FROM fleet_sheet_audit WHERE sheet_id=?",(sh["id"],)).fetchone()
    return {**meta(sh),"created_at":dates["created_at"],"modified_at":dates["modified_at"]}

def folder_meta(row,level,count=None):
    result={k:row[k] for k in ("id","name","created_by","created_at","modified_at","revision","description")}
    result["access_level"]=level
    result["owner_id"]=owner_id(row)
    if count is not None: result["sheet_count"]=count
    if level=="manage": result["access"]=json.loads(row["access_json"])
    return result

def list_folders(actor,manager=False):
    init()
    with read_conn() as db:
        result=[]
        for row in db.execute("SELECT * FROM fleet_sheet_folders ORDER BY name COLLATE NOCASE,id"):
            level=folder_level(row,actor,manager)
            if level=="none": continue
            count=sum(_sheet_access(db,s,actor,manager)!="none" for s in db.execute("SELECT * FROM fleet_sheets WHERE folder_id=? AND archived=0",(row["id"],)))
            result.append(folder_meta(row,level,count))
        return result

def folder_contents(fid,actor,manager=False):
    """Return only sheets visible to this actor, from a single database snapshot."""
    init()
    with read_conn() as db:
        row,level=require_folder(db,fid,actor,manager,"read")
        visible=[]
        for sh in db.execute("SELECT * FROM fleet_sheets WHERE folder_id=? AND archived=0 ORDER BY name COLLATE NOCASE,id",(fid,)):
            access=_sheet_access(db,sh,actor,manager)
            if access!="none": visible.append({**catalog_sheet_meta(db,sh),"access_level":access})
        return {"folder":folder_meta(row,level,len(visible)),"sheets":visible}

def create_folder(name,actor,access=None):
    init()
    cfg=clean_folder_access(access if access is not None else {"default_level":"none","members":{}})
    fid=uuid.uuid4().hex
    with write_tx() as db:
        db.execute("INSERT INTO fleet_sheet_folders(id,name,created_by,access_json) VALUES(?,?,?,?)",(fid,clean_name(name),str(actor),json.dumps(cfg)))
        return folder_meta(folder(db,fid),"manage",0)

def update_folder(fid,body,actor,manager=False):
    init()
    with write_tx() as db:
        row,_=require_folder(db,fid,actor,manager,"manage")
        if type(body.get("revision")) is not int or body["revision"]!=row["revision"]: raise Conflict()
        name=clean_name(body.get("name",row["name"]))
        cfg=clean_folder_access(body["access"]) if "access" in body else json.loads(row["access_json"])
        description=body.get("description",row["description"])
        if not isinstance(description,str) or len(description)>2000: raise ValueError("Description limit is 2000 characters")
        db.execute("UPDATE fleet_sheet_folders SET name=?,access_json=?,description=?,revision=revision+1,modified_at=CURRENT_TIMESTAMP WHERE id=?",(name,json.dumps(cfg),description.strip(),fid))
        return folder_meta(folder(db,fid),"manage")

def delete_folder(fid,actor,manager=False):
    init()
    with write_tx() as db:
        require_folder(db,fid,actor,manager,"manage")
        if db.execute("SELECT 1 FROM fleet_sheets WHERE folder_id=? AND archived=0",(fid,)).fetchone(): raise ValueError("Move sheets out before deleting this folder")
        db.execute("UPDATE fleet_sheets SET folder_id=NULL WHERE folder_id=? AND archived=1",(fid,))
        db.execute("DELETE FROM fleet_sheet_folders WHERE id=?",(fid,))

def _ownership_resource(db,kind,rid,actor,manager):
    row=folder(db,rid) if kind=="folder" else sheet(db,rid)
    if not manager and owner_id(row)!=str(actor):
        raise PermissionError("Only the current owner or a manager can transfer ownership")
    if kind=="sheet" and _sheet_access(db,row,actor,manager) not in ("full","admin"):
        raise PermissionError("Full sheet access is required to transfer ownership")
    return row

def _eligible_owner(db,kind,row,profile):
    if str(profile["id"])==owner_id(row): return False
    if kind=="folder": return True
    # Never grant access to an otherwise inaccessible sheet or its parent folder.
    elevated=profile.get("role") in ("developer","super_admin","manager","admin")
    return _sheet_access(db,row,str(profile["id"]),elevated) in ("full","admin")

def ownership_options(kind,rid,actor,manager,profiles):
    init()
    with read_conn() as db:
        row=_ownership_resource(db,kind,rid,actor,manager)
        return {"owner_id":owner_id(row),"revision":row["revision"],
                "users":[p for p in profiles if _eligible_owner(db,kind,row,p)]}

def transfer_ownership(kind,rid,actor,manager,target,revision,actor_name=""):
    init()
    with write_tx() as db:
        row=_ownership_resource(db,kind,rid,actor,manager)
        if type(revision) is not int or revision!=row["revision"]: raise Conflict()
        if not _eligible_owner(db,kind,row,target):
            raise ValueError("New owner must be different and have full sheet access")
        previous=owner_id(row)
        new=str(target["id"])
        if kind=="folder":
            db.execute("UPDATE fleet_sheet_folders SET owner_id=?,revision=revision+1,modified_at=CURRENT_TIMESTAMP WHERE id=?",(new,rid))
        else:
            db.execute("UPDATE fleet_sheets SET owner_id=?,revision=revision+1 WHERE id=?",(new,rid))
            audit(db,rid,actor,"transfer_ownership: "+previous+" -> "+new,actor_name)
        db.execute("INSERT INTO fleet_sheet_ownership_audit(resource_type,resource_id,previous_owner,new_owner,actor) VALUES(?,?,?,?,?)",(kind,rid,previous,new,str(actor)))
        return {"owner_id":new,"revision":row["revision"]+1}

def move_sheet(sid,fid,actor,manager=False):
    if not manager: raise PermissionError("Only managers can move existing sheets between folders")
    init()
    with write_tx() as db:
        sh=sheet(db,sid)
        if fid: require_folder(db,fid,actor,manager,"create")
        db.execute("UPDATE fleet_sheets SET folder_id=?,revision=revision+1 WHERE id=?",(fid,sid))
        for affected in (sh["folder_id"],fid):
            if affected: db.execute("UPDATE fleet_sheet_folders SET modified_at=CURRENT_TIMESTAMP WHERE id=?",(affected,))
        audit(db,sid,actor,"move_folder")
        return meta(sheet(db,sid))

def effective_access(sid,actor_id,is_manager=False):
    init()
    with read_conn() as db:
        return _sheet_access(db,sheet(db,sid),actor_id,is_manager)

def get_access(sid):
    init()
    with read_conn() as db:
        sh=sheet(db,sid)
        return {"access":_access_from_settings(settings(db,sid)),"revision":sh["revision"]}

def save_access(sid,body,actor,actor_name=""):
    init()
    acc=clean_access(body)
    with write_tx() as db:
        sheet(db,sid)
        cfg=settings(db,sid)
        cfg["access"]=acc
        db.execute("INSERT INTO fleet_sheet_settings(sheet_id,data_json) VALUES(?,?) ON CONFLICT(sheet_id) DO UPDATE SET data_json=excluded.data_json",(sid,json.dumps(cfg)))
        db.execute("UPDATE fleet_sheets SET revision=revision+1 WHERE id=?",(sid,))
        audit(db,sid,actor,"access_update",actor_name)
    return acc

def list_sheets(actor_id=None,is_manager=True):
    init()
    with read_conn() as db:
        rows=db.execute("SELECT * FROM fleet_sheets WHERE archived=0 ORDER BY name,id").fetchall()
        if is_manager or actor_id is None:
            return [{**catalog_sheet_meta(db,s),"access_level":"admin"} for s in rows]
        out=[]
        uid=str(actor_id)
        for s in rows:
            lvl=_sheet_access(db,s,uid)
            if lvl!="none":
                out.append({**catalog_sheet_meta(db,s),"access_level":lvl})
        return out

def create(name,actor,folder_id=None,manager=False):
    init()
    sid=uuid.uuid4().hex
    with write_tx() as db:
        if folder_id: require_folder(db,folder_id,actor,manager,"create")
        db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by,folder_id) VALUES(?,?,?,?,?)",(sid,clean_name(name),json.dumps(columns()),actor,folder_id))
        if folder_id: db.execute("UPDATE fleet_sheet_folders SET modified_at=CURRENT_TIMESTAMP WHERE id=?",(folder_id,))
        append_blank_rows(db,sid,50)
        audit(db,sid,actor,"create")
    return sid

def import_new_sheets(workbooks, actor, token, folder_id=None, manager=False):
    """Create selected worksheet grids atomically; repeated requests are idempotent."""
    init()
    if not isinstance(token,str) or not 1<=len(token)<=100: raise ValueError("Invalid import token")
    if not 1<=len(workbooks)<=20: raise ValueError("Select 1–20 worksheets")
    with write_tx() as db:
        db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_import_receipts(actor TEXT NOT NULL, token TEXT NOT NULL, result_json TEXT NOT NULL, PRIMARY KEY(actor,token))")
        if folder_id:
            require_folder(db,folder_id,actor,manager,"create")
            token="folder:"+folder_id+":"+token
        receipt=db.execute("SELECT result_json FROM fleet_sheet_import_receipts WHERE actor=? AND token=?",(actor,token)).fetchone()
        if receipt: return json.loads(receipt[0])
        result=[]
        for name,headers,records in workbooks:
            name=clean_name(name)
            if not 1<=len(headers)<=100 or len(records)>10000 or len(headers)*len(records)>200000: raise ValueError("Import limit: 100 columns, 10,000 rows and 200,000 cells per worksheet")
            if any(len(r)!=len(headers) for r in records): raise ValueError("Invalid row width")
            cols=[import_column(h,records,i) for i,h in enumerate(headers)]
            sid=uuid.uuid4().hex
            db.execute("INSERT INTO fleet_sheets(id,name,columns_json,created_by,folder_id) VALUES(?,?,?,?,?)",(sid,name,json.dumps(cols),actor,folder_id))
            if folder_id: db.execute("UPDATE fleet_sheet_folders SET modified_at=CURRENT_TIMESTAMP WHERE id=?",(folder_id,))
            for i,record in enumerate(records):
                if len(record)!=len(cols): raise ValueError("Invalid row width")
                vals={c["id"]:import_cell(c,v) for c,v in zip(cols,record) if v is not None}
                db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(?,?,?,?)",(uuid.uuid4().hex,sid,i+1,json.dumps(vals,allow_nan=False)))
            audit(db,sid,actor,"import_new_sheet")
            result.append({"id":sid,"name":name,"rows":len(records),"columns":len(cols)})
        db.execute("INSERT INTO fleet_sheet_import_receipts(actor,token,result_json) VALUES(?,?,?)",(actor,token,json.dumps(result)))
        return result


def import_cell(col, value):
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

def import_column(header, records, index):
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

def import_into_sheet(sid, grid, actor, manager, token, actor_name="", mapping=None):
    """Append a worksheet with automatic columns in one transaction."""
    init()
    if not isinstance(token,str) or not 1<=len(token)<=100: raise ValueError("Invalid import token")
    _,headers,records=grid
    if not 1<=len(headers)<=100 or len(records)>10000 or len(headers)*len(records)>200000:
        raise ValueError("Worksheet exceeds import limits")
    if not records: raise ValueError("Worksheet has no data rows")
    if any(len(r)!=len(headers) for r in records): raise ValueError("Invalid row width")
    if mapping is not None and (not isinstance(mapping,list) or len(mapping)!=len(headers) or any(x is not None and not isinstance(x,str) for x in mapping)):
        raise ValueError("Invalid column mapping")
    with write_tx() as db:
        sh=sheet(db,sid)
        cfg=settings(db,sid)
        if _sheet_access(db,sh,actor,manager) not in ("full","admin"): raise PermissionError("Full sheet access required")
        db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_import_receipts(actor TEXT NOT NULL, token TEXT NOT NULL, result_json TEXT NOT NULL, PRIMARY KEY(actor,token))")
        key="into:"+sid+":"+token
        receipt=db.execute("SELECT result_json FROM fleet_sheet_import_receipts WHERE actor=? AND token=?",(actor,key)).fetchone()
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
                    c=import_column(name,records,i)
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
                try: vals[c["id"]]=import_cell(c,v)
                except (ValueError,TypeError,OverflowError) as e:
                    raise ValueError("Data row "+str(rownum)+", column '"+h+"': "+str(e)) from e
            if not vals: continue
            vals=rules_apply(cfg,vals)
            protect_locked(cols,{},vals,manager)
            values.append(vals)
        if not values: raise ValueError("No data remains in selected columns")
        blanks=db.execute("SELECT id FROM fleet_sheet_rows r WHERE sheet_id=? AND values_json='{}' AND revision=1 AND NOT EXISTS (SELECT 1 FROM fleet_sheet_comments WHERE row_id=r.id) AND NOT EXISTS (SELECT 1 FROM fleet_sheet_files WHERE row_id=r.id) AND NOT EXISTS (SELECT 1 FROM fleet_sheet_cell_styles WHERE row_id=r.id) ORDER BY position,id LIMIT ?",(sid,len(values))).fetchall()
        for r,val in zip(blanks,values):
            db.execute("UPDATE fleet_sheet_rows SET values_json=?,revision=revision+1 WHERE id=?",(json.dumps(val,allow_nan=False),r["id"]))
        extra=values[len(blanks):]
        pos=db.execute("SELECT COALESCE(MAX(position),0)+1 FROM fleet_sheet_rows WHERE sheet_id=?",(sid,)).fetchone()[0]
        if pos+len(extra)-1>100000: raise ValueError("Row limit reached")
        db.executemany("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json) VALUES(?,?,?,?)",[(uuid.uuid4().hex,sid,pos+i,json.dumps(v,allow_nan=False)) for i,v in enumerate(extra)])
        db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
        audit(db,sid,actor,"import_workbook",actor_name)
        result=[{"id":sid,"name":sh["name"],"rows":len(values),"columns":len(cols),"created_columns":created}]
        db.execute("INSERT INTO fleet_sheet_import_receipts(actor,token,result_json) VALUES(?,?,?)",(actor,key,json.dumps(result)))
        return result

def settings(db,sid):
    r=db.execute("SELECT data_json FROM fleet_sheet_settings WHERE sheet_id=?",(sid,)).fetchone()
    return json.loads(r[0]) if r else {"views":[],"rules":[]}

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
        comment_counts={}
        file_counts={}
        if rows:
            ids=[r["id"] for r in rows]
            placeholders=",".join("?" for _ in ids)
            for st in db.execute("SELECT row_id,column_id,style_json FROM fleet_sheet_cell_styles WHERE row_id IN ("+placeholders+")",ids):
                styles.setdefault(st["row_id"],{})[st["column_id"]]=json.loads(st["style_json"])
            for cc in db.execute("SELECT row_id,COUNT(*) AS cnt FROM fleet_sheet_comments WHERE row_id IN ("+placeholders+") GROUP BY row_id",ids):
                comment_counts[cc["row_id"]]=cc["cnt"]
            for fc in db.execute("SELECT row_id,COUNT(*) AS cnt FROM fleet_sheet_files WHERE row_id IN ("+placeholders+") GROUP BY row_id",ids):
                file_counts[fc["row_id"]]=fc["cnt"]
        return {"sheet":meta(s),"rows":[{"id":r["id"],"revision":r["revision"],"values":display_values(cols,json.loads(r["values_json"])),"stored_values":json.loads(r["values_json"]),"styles":styles.get(r["id"],{}),"comment_count":comment_counts.get(r["id"],0),"file_count":file_counts.get(r["id"],0)} for r in rows],"total":total,"cursor":cursor,"settings":settings(db,sid)}

def mutate(sid,body,actor,manager,actor_name=""):
    init()
    op=body.get("op")
    if not isinstance(op,str): raise ValueError("Invalid operation")
    if op in ("cell","restore","delete_row","style","insert_row") and not isinstance(body.get("row"),str): raise ValueError("Invalid row ID")
    with write_tx() as db:
        s=sheet(db,sid)
        if s["folder_id"] and not manager:
            lvl=_sheet_access(db,s,actor)
            if lvl in ("none","read") or (lvl=="limited" and op not in ("cell","restore","style")):
                raise PermissionError("Folder access does not allow this action")
        if op in ("rename","column","archive","format","settings","reorder_column","resize_column","column_properties","delete_column"):
            if not manager:
                acc=_access_from_settings(settings(db,sid))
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
                prev_cfg=settings(db,sid)
                if not manager and rules!=prev_cfg.get("rules",[]):
                    raise PermissionError("Only managers can change shared automation rules")
                next_cfg={"views":views,"rules":rules}
                if "access" in prev_cfg: next_cfg["access"]=prev_cfg["access"]
                db.execute("INSERT INTO fleet_sheet_settings(sheet_id,data_json) VALUES(?,?) ON CONFLICT(sheet_id) DO UPDATE SET data_json=excluded.data_json",(sid,json.dumps(next_cfg)))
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
                    if "format" in body and body["format"] is not None:
                        c["format"]=clean_column_format(body["format"])
                    if "type" in body and body["type"]!=c["type"]:
                        kind=body["type"]
                        if kind not in MUTABLE_COLUMN_TYPES or c["type"]=="formula" or column_dependencies(cols,cfg,cid): raise ValueError("Cannot change this column type")
                        fields=db.execute("SELECT fields_json FROM fleet_sheet_summary_fields WHERE sheet_id=?",(sid,)).fetchone()
                        if fields and any(f.get("column")==cid for f in json.loads(fields[0])): raise ValueError("Remove dependent summary fields first")
                        if db.execute("SELECT 1 FROM fleet_sheet_rows WHERE sheet_id=? AND json_extract(values_json,'$.' || ?) IS NOT NULL LIMIT 1",(sid,cid)).fetchone(): raise ValueError("Clear existing values before changing column type")
                        c["type"]=kind
                        c.pop("options",None)
                        c.pop("option_colors",None)
                        c.pop("symbol_set",None)
                    if "options" in body and c["type"] in ("select","multiselect"):
                        opts=body["options"]
                        if not isinstance(opts,list) or not 1<=len(opts)<=50: raise ValueError("1–50 options required")
                        opts=list(dict.fromkeys(clean_name(v) for v in opts))
                        for row in db.execute("SELECT DISTINCT json_extract(values_json,'$.' || ?) AS v FROM fleet_sheet_rows WHERE sheet_id=?",(cid,sid)):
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
                            for row in db.execute("SELECT DISTINCT json_extract(values_json,'$.' || ?) AS v FROM fleet_sheet_rows WHERE sheet_id=?",(cid,sid)):
                                if row["v"] is not None and row["v"] not in allowed:
                                    raise ValueError("Clear existing symbols before switching symbol set")
                            c["symbol_set"]=sset
                    if c["type"] in ("select","multiselect") and not c.get("options"): raise ValueError("Dropdown requires options")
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
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
            elif op=="format":
                cols=json.loads(s["columns_json"])
                c=next((c for c in cols if c["id"]==body.get("column")),None)
                if not c: raise ValueError("Unknown column")
                c["name"]=clean_name(body.get("name",c["name"]))
                c["format"]=clean_column_format(body.get("format",{}))
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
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
                db.execute("UPDATE fleet_sheets SET columns_json=?,revision=revision+1 WHERE id=?",(json.dumps(cols),sid))
        elif op=="add_rows":
            n=body.get("count",50)
            if type(n) is not int or not 1<=n<=500: raise ValueError("Add 1–500 rows")
            append_blank_rows(db,sid,n)
        elif op=="move_row":
            if not manager:
                acc=_access_from_settings(settings(db,sid))
                if acc["members"].get(str(actor),acc["default_level"])!="full": raise PermissionError("Full sheet access required")
            expected=body.get("cursor")
            actual=db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=?",(sid,)).fetchone()[0]
            if type(expected) is not int or expected!=actual: raise Conflict()
            ordered=db.execute("SELECT id,position FROM fleet_sheet_rows WHERE sheet_id=? ORDER BY position,id",(sid,)).fetchall()
            ids=[r["id"] for r in ordered]
            source,target=body.get("row"),body.get("target")
            if source not in ids or target not in ids: raise Missing()
            if source==target: raise ValueError("Choose a different row")
            idx=ids.index(source)
            inverse={"row":source,"target":ids[idx+1] if idx+1<len(ids) else ids[idx-1],"below":idx==len(ids)-1}
            moved=list(ids);moved.remove(source);moved.insert(moved.index(target)+(1 if body.get("below") is True else 0),source)
            db.executemany("UPDATE fleet_sheet_rows SET position=? WHERE sheet_id=? AND id=?",[(ordered[i]["position"],sid,rid) for i,rid in enumerate(moved) if rid!=ids[i]])
        elif op=="restore_deleted_row":
            if not manager: raise PermissionError("Manager access required")
            db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_deleted_rows(id TEXT PRIMARY KEY,sheet_id TEXT NOT NULL, snapshot_json TEXT NOT NULL, deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            snap=db.execute("SELECT snapshot_json FROM fleet_sheet_deleted_rows WHERE id=? AND sheet_id=?",(body.get("row"),sid)).fetchone()
            if not snap: raise Missing()
            snap=json.loads(snap[0]);r=snap["row"];cols=json.loads(s["columns_json"])
            vals=validated_values(cols,json.loads(r["values_json"]))
            if db.execute("SELECT 1 FROM fleet_sheet_rows WHERE id=?",(r["id"],)).fetchone(): raise Conflict()
            pos=r["position"]
            db.execute("UPDATE fleet_sheet_rows SET position=position+1 WHERE sheet_id=? AND position>=?",(sid,pos))
            db.execute("INSERT INTO fleet_sheet_rows(id,sheet_id,position,values_json,revision) VALUES(?,?,?,?,?)",(r["id"],sid,pos,json.dumps(vals),r["revision"]+1))
            for st in snap["styles"]:
                if not any(c["id"]==st["column_id"] for c in cols): raise ValueError("Column structure changed; row remains in recovery storage")
                db.execute("INSERT INTO fleet_sheet_cell_styles(row_id,column_id,style_json) VALUES(?,?,?)",(r["id"],st["column_id"],st["style_json"]))
            db.execute("DELETE FROM fleet_sheet_deleted_rows WHERE id=?",(r["id"],))
        elif op=="restore_rows":
            entries=body.get("rows")
            if not isinstance(entries,list) or not 1<=len(entries)<=1000: raise ValueError("Invalid restore")
            cols=json.loads(s["columns_json"]);restored=[];seen=set()
            for entry in entries:
                if not isinstance(entry,dict) or not isinstance(entry.get("row"),str) or entry["row"] in seen: raise ValueError("Invalid row")
                rid=entry["row"];seen.add(rid)
                r=db.execute("SELECT * FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,rid)).fetchone()
                if not r: raise Missing()
                if type(entry.get("revision")) is not int or entry["revision"]!=r["revision"]: raise Conflict()
                before=json.loads(r["values_json"]);vals=validated_values(cols,entry.get("values"))
                protect_locked(cols,before,vals,manager)
                db.execute("UPDATE fleet_sheet_rows SET values_json=?,revision=revision+1 WHERE id=?",(json.dumps(vals,allow_nan=False),rid))
                restored.append({"row":rid,"revision":r["revision"]+1,"values":before})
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
            restored=[]
            for rid,(rev,vals,original) in grouped.items():
                vals=rules_apply(cfg,vals)
                protect_locked(cols,original,vals,manager)
                db.execute("UPDATE fleet_sheet_rows SET values_json=?,revision=revision+1 WHERE id=?",(json.dumps(vals,allow_nan=False),rid))
                restored.append({"row":rid,"revision":rev+1,"values":original})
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
                for table in ("fleet_sheet_comments","fleet_sheet_files"):
                    if db.execute("SELECT 1 FROM "+table+" WHERE row_id=? LIMIT 1",(r["id"],)).fetchone():
                        raise ValueError("This row has linked notes or files. Move or remove them explicitly before deleting.")
                db.execute("CREATE TABLE IF NOT EXISTS fleet_sheet_deleted_rows(id TEXT PRIMARY KEY,sheet_id TEXT NOT NULL, snapshot_json TEXT NOT NULL, deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                styles=[dict(x) for x in db.execute("SELECT column_id,style_json FROM fleet_sheet_cell_styles WHERE row_id=?",(r["id"],))]
                db.execute("INSERT OR REPLACE INTO fleet_sheet_deleted_rows(id,sheet_id,snapshot_json) VALUES(?,?,?)",(r["id"],sid,json.dumps({"row":dict(r),"styles":styles})))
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
        new_cursor=audit(db,sid,actor,op,actor_name)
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

def events(sid,after=0):
    init()
    with read_conn() as db:
        sheet(db,sid)
        cursor=db.execute("SELECT COALESCE(MAX(id),0) FROM fleet_sheet_audit WHERE sheet_id=?",(sid,)).fetchone()[0]
        rows=db.execute("SELECT id,actor,actor_name,action,created_at FROM fleet_sheet_audit WHERE sheet_id=? AND id>? ORDER BY id DESC LIMIT 100",(sid,after)).fetchall()
        return {"cursor":cursor,"events":[dict(r) for r in rows]}

def row_exists(db,sid,rid):
    sheet(db,sid)
    if not db.execute("SELECT 1 FROM fleet_sheet_rows WHERE sheet_id=? AND id=?",(sid,rid)).fetchone(): raise Missing()

def _row_meta_map(db,sid,cols):
    primary_id=cols[0]["id"] if cols else None
    out={}
    for idx,r in enumerate(db.execute("SELECT id,values_json FROM fleet_sheet_rows WHERE sheet_id=? ORDER BY position,id",(sid,)),1):
        preview=""
        if primary_id:
            try:
                v=json.loads(r["values_json"]).get(primary_id)
                if isinstance(v,list): preview=", ".join(str(x) for x in v)
                elif v is not None: preview=str(v)
            except Exception:
                preview=""
        out[r["id"]]=(idx,preview[:80])
    return out

def _used_file_bytes(db,sid):
    u1=db.execute("SELECT COALESCE(SUM(size),0) FROM fleet_sheet_files WHERE sheet_id=?",(sid,)).fetchone()[0]
    u2=db.execute("SELECT COALESCE(SUM(size),0) FROM fleet_sheet_sheet_files WHERE sheet_id=?",(sid,)).fetchone()[0]
    return u1+u2

def row_details(sid,rid):
    init()
    with read_conn() as db:
        row_exists(db,sid,rid)
        comments=db.execute("SELECT id,actor,actor_name,message,created_at FROM fleet_sheet_comments WHERE sheet_id=? AND row_id=? ORDER BY created_at DESC LIMIT 200",(sid,rid)).fetchall()
        files=db.execute("SELECT id,actor,actor_name,name,size,created_at,kind FROM fleet_sheet_files WHERE sheet_id=? AND row_id=? ORDER BY created_at DESC",(sid,rid)).fetchall()
        return {"comments":[dict(r) for r in comments],"files":[dict(r) for r in files]}

def add_comment(sid,rid,actor,message,actor_name=""):
    if not isinstance(message,str) or not message.strip() or len(message)>4000: raise ValueError("Comment must contain 1–4000 characters")
    init()
    with write_tx() as db:
        row_exists(db,sid,rid)
        db.execute("INSERT INTO fleet_sheet_comments(id,sheet_id,row_id,actor,actor_name,message) VALUES(?,?,?,?,?,?)",(uuid.uuid4().hex,sid,rid,actor,str(actor_name or "")[:100],message.strip()))
        audit(db,sid,actor,"comment",actor_name)

def delete_comment(sid,cid,actor,manager,actor_name=""):
    init()
    with write_tx() as db:
        sheet(db,sid)
        r=db.execute("SELECT id,actor FROM fleet_sheet_comments WHERE sheet_id=? AND id=?",(sid,cid)).fetchone()
        if not r: raise Missing()
        if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the author or a manager can delete this comment")
        db.execute("DELETE FROM fleet_sheet_comments WHERE id=?",(cid,))
        audit(db,sid,actor,"delete_comment",actor_name)

def add_file(sid,rid,actor,name,data,kind="attachment",actor_name=""):
    if kind not in ("attachment","invoice"): raise ValueError("Invalid file category")
    name=clean_name(name)
    if not data or len(data)>2*1024*1024: raise ValueError("File limit is 2 MiB")
    init()
    with write_tx() as db:
        row_exists(db,sid,rid)
        if _used_file_bytes(db,sid)+len(data)>SHEET_FILE_LIMIT: raise ValueError("Sheet attachment limit is 50 MiB")
        db.execute("INSERT INTO fleet_sheet_files(id,sheet_id,row_id,actor,actor_name,name,size,data,kind) VALUES(?,?,?,?,?,?,?,?,?)",(uuid.uuid4().hex,sid,rid,actor,str(actor_name or "")[:100],name,len(data),data,kind))
        audit(db,sid,actor,kind,actor_name)

def add_sheet_file(sid,actor,name,data,kind="attachment",actor_name=""):
    if kind not in ("attachment","invoice"): raise ValueError("Invalid file category")
    name=clean_name(name)
    if not data or len(data)>2*1024*1024: raise ValueError("File limit is 2 MiB")
    init()
    with write_tx() as db:
        sheet(db,sid)
        if _used_file_bytes(db,sid)+len(data)>SHEET_FILE_LIMIT: raise ValueError("Sheet attachment limit is 50 MiB")
        fid=uuid.uuid4().hex
        db.execute("INSERT INTO fleet_sheet_sheet_files(id,sheet_id,actor,actor_name,name,size,data,kind) VALUES(?,?,?,?,?,?,?,?)",(fid,sid,actor,str(actor_name or "")[:100],name,len(data),data,kind))
        audit(db,sid,actor,"sheet_"+kind,actor_name)
        return fid

def get_file(sid,rid,fid):
    init()
    with read_conn() as db:
        row_exists(db,sid,rid)
        r=db.execute("SELECT name,data FROM fleet_sheet_files WHERE sheet_id=? AND row_id=? AND id=?",(sid,rid,fid)).fetchone()
        if not r: raise Missing()
        return r["name"],r["data"]

def get_sheet_file(sid,fid):
    init()
    with read_conn() as db:
        sheet(db,sid)
        r=db.execute("SELECT name,data FROM fleet_sheet_sheet_files WHERE sheet_id=? AND id=?",(sid,fid)).fetchone()
        if not r: raise Missing()
        return r["name"],r["data"]

def delete_file(sid,fid,actor,manager,rid=None,actor_name=""):
    init()
    with write_tx() as db:
        sheet(db,sid)
        if rid:
            r=db.execute("SELECT id,actor FROM fleet_sheet_files WHERE sheet_id=? AND row_id=? AND id=?",(sid,rid,fid)).fetchone()
            if not r: raise Missing()
            if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the uploader or a manager can delete this file")
            db.execute("DELETE FROM fleet_sheet_files WHERE id=?",(fid,))
        else:
            r=db.execute("SELECT id,actor FROM fleet_sheet_sheet_files WHERE sheet_id=? AND id=?",(sid,fid)).fetchone()
            if not r: raise Missing()
            if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the uploader or a manager can delete this file")
            db.execute("DELETE FROM fleet_sheet_sheet_files WHERE id=?",(fid,))
        audit(db,sid,actor,"delete_file",actor_name)

def all_files(sid,kind=None):
    init()
    with read_conn() as db:
        s=sheet(db,sid)
        cols=json.loads(s["columns_json"])
        row_map=_row_meta_map(db,sid,cols)
        items=[]
        q_row="SELECT id,row_id,actor,actor_name,name,size,kind,created_at FROM fleet_sheet_files WHERE sheet_id=?"
        q_sheet="SELECT id,actor,actor_name,name,size,kind,created_at FROM fleet_sheet_sheet_files WHERE sheet_id=?"
        args_row=[sid]; args_sheet=[sid]
        if kind in ("attachment","invoice"):
            q_row+=" AND kind=?"; args_row.append(kind)
            q_sheet+=" AND kind=?"; args_sheet.append(kind)
        for r in db.execute(q_row,args_row):
            idx,preview=row_map.get(r["row_id"],(0,""))
            items.append({"id":r["id"],"scope":"row","row_id":r["row_id"],"row_index":idx,"row_preview":preview,"actor":r["actor"],"actor_name":r["actor_name"],"name":r["name"],"size":r["size"],"kind":r["kind"] or "attachment","created_at":r["created_at"]})
        for r in db.execute(q_sheet,args_sheet):
            items.append({"id":r["id"],"scope":"sheet","row_id":None,"row_index":0,"row_preview":"","actor":r["actor"],"actor_name":r["actor_name"],"name":r["name"],"size":r["size"],"kind":r["kind"] or "attachment","created_at":r["created_at"]})
        items.sort(key=lambda x:(x["created_at"],x["id"]),reverse=True)
        return {"files":items,"used_bytes":_used_file_bytes(db,sid),"limit_bytes":SHEET_FILE_LIMIT}

def all_conversations(sid):
    init()
    with read_conn() as db:
        s=sheet(db,sid)
        cols=json.loads(s["columns_json"])
        row_map=_row_meta_map(db,sid,cols)
        items=[]
        for r in db.execute("SELECT id,row_id,actor,actor_name,message,created_at FROM fleet_sheet_comments WHERE sheet_id=? ORDER BY created_at DESC,id DESC LIMIT 250",(sid,)):
            idx,preview=row_map.get(r["row_id"],(0,""))
            items.append({"id":r["id"],"scope":"row","row_id":r["row_id"],"row_index":idx,"row_preview":preview,"actor":r["actor"],"actor_name":r["actor_name"],"message":r["message"],"created_at":r["created_at"]})
        for r in db.execute("SELECT id,actor,actor_name,message,created_at FROM fleet_sheet_notes WHERE sheet_id=? ORDER BY created_at DESC,id DESC LIMIT 250",(sid,)):
            items.append({"id":r["id"],"scope":"sheet","row_id":None,"row_index":0,"row_preview":"","actor":r["actor"],"actor_name":r["actor_name"],"message":r["message"],"created_at":r["created_at"]})
        items.sort(key=lambda x:(x["created_at"],x["id"]),reverse=True)
        return {"items":items[:300]}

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
        out=[]
        for r in rows:
            vals=display_values(cols,json.loads(r[0]))
            for k,v in list(vals.items()):
                if isinstance(v,list): vals[k]=", ".join(str(x) for x in v)
            out.append(vals)
        return cols,out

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
        return [dict(r) for r in db.execute("SELECT id,actor,actor_name,message,created_at FROM fleet_sheet_notes WHERE sheet_id=? ORDER BY created_at DESC,id DESC LIMIT 200",(sid,))]

def add_sheet_note(sid,actor,message,actor_name=""):
    if not isinstance(message,str) or not message.strip() or len(message)>4000: raise ValueError("Note must contain 1–4000 characters")
    init()
    with write_tx() as db:
        sheet(db,sid)
        db.execute("INSERT INTO fleet_sheet_notes(id,sheet_id,actor,actor_name,message) VALUES(?,?,?,?,?)",(uuid.uuid4().hex,sid,actor,str(actor_name or "")[:100],message.strip()))
        audit(db,sid,actor,"sheet_note",actor_name)

def delete_sheet_note(sid,nid,actor,manager,actor_name=""):
    init()
    with write_tx() as db:
        sheet(db,sid)
        r=db.execute("SELECT id,actor FROM fleet_sheet_notes WHERE sheet_id=? AND id=?",(sid,nid)).fetchone()
        if not r: raise Missing()
        if not manager and str(r["actor"])!=str(actor): raise PermissionError("Only the author or a manager can delete this note")
        db.execute("DELETE FROM fleet_sheet_notes WHERE id=?",(nid,))
        audit(db,sid,actor,"delete_sheet_note",actor_name)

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
