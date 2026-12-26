"""Storage-independent Fleet Sheets validation, formulas and formatting rules."""
import json
import math
from datetime import date

ALLOWED_COLORS=("default","red","green","blue","amber","purple","teal","orange","slate","rose","indigo","gray")
ALLOWED_FONTS=("Inter","Arial","Georgia","Verdana","Trebuchet MS","monospace")
COLUMN_TYPES=("text","number","date","checkbox","select","multiselect","formula","case","duration","symbols","link")
MUTABLE_COLUMN_TYPES=("text","number","date","checkbox","select","multiselect","case","duration","symbols","link")
SYMBOL_SETS={
    "dots":("🟢","🟡","🔴","⚪"),
    "flags":("🚩","🟢","🟡","🔵"),
    "stars":("★","★★","★★★","★★★★","★★★★★"),
    "arrows":("⬆️","↗️","➡️","↘️","⬇️"),
    "priority":("High","Medium","Low","None"),
}
ACCESS_LEVELS=("full","limited","read","none")
SHEET_FILE_LIMIT=50*1024*1024
class Conflict(Exception): pass
class Missing(Exception): pass

def columns():
    return []

def clean_name(value):
    if not isinstance(value,str) or not value.strip() or len(value.strip()) > 100:
        raise ValueError("Name must contain 1–100 characters")
    return value.strip()

def owner_id(row):
    return str(row["owner_id"] or row["created_by"])

def meta(s):
    return {"id":s["id"],"name":s["name"],"columns":json.loads(s["columns_json"]),"revision":s["revision"],"created_by":s["created_by"],"owner_id":owner_id(s),"folder_id":s["folder_id"]}

def clean_access(raw):
    if not isinstance(raw,dict):
        return {"default_level":"full","members":{}}
    default_level=raw.get("default_level","full")
    if default_level not in ACCESS_LEVELS:
        raise ValueError("Invalid default access level")
    raw_members=raw.get("members",{})
    if not isinstance(raw_members,dict) or len(raw_members)>500:
        raise ValueError("Invalid member access list")
    members={}
    for k,v in raw_members.items():
        uid=str(k).strip()
        if not uid or len(uid)>64: continue
        if v not in ACCESS_LEVELS: raise ValueError("Invalid member access level")
        members[uid]=v
    return {"default_level":default_level,"members":members}

def _access_from_settings(cfg):
    try:
        return clean_access(cfg.get("access"))
    except ValueError:
        return {"default_level":"full","members":{}}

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

def clean_option_colors(raw,opts):
    if raw is None: return {}
    if not isinstance(raw,dict): raise ValueError("Invalid option colors")
    out={}
    opt_set=set(opts)
    for k,v in raw.items():
        if k not in opt_set or not isinstance(v,str):
            continue
        if v in ALLOWED_COLORS and v!="default":
            out[k]=v
        elif len(v) in (4,7) and v.startswith("#") and all(ch in "0123456789abcdefABCDEF" for ch in v[1:]):
            h=v[1:].lower()
            out[k]="#"+("".join(ch*2 for ch in h) if len(h)==3 else h)
    return out

def validate(col,v):
    t=col["type"]
    if t=="formula": raise ValueError("Calculated columns are read-only")
    if v is None: return None
    if t=="checkbox" and not isinstance(v,bool): raise ValueError("Expected checkbox")
    if t=="number" and (type(v) not in (int,float) or not math.isfinite(v) or abs(v)>1e100): raise ValueError("Expected finite number")
    if t=="duration" and (type(v) is not int or not 0<=v<=52560000): raise ValueError("Duration must be a nonnegative whole number of minutes")
    if t=="symbols":
        allowed=SYMBOL_SETS.get(col.get("symbol_set","dots"),SYMBOL_SETS["dots"])
        if not isinstance(v,str) or v not in allowed: raise ValueError("Invalid status symbol")
    if t=="multiselect":
        if not isinstance(v,list) or len(v)>50: raise ValueError("Expected list of options")
        opts=col.get("options",[])
        cleaned=[]
        for item in v:
            if not isinstance(item,str) or item not in opts: raise ValueError("Invalid option")
            if item not in cleaned: cleaned.append(item)
        return cleaned if cleaned else None
    if t=="link":
        if not isinstance(v,str) or len(v)>2000: raise ValueError("Invalid link")
        low=v.strip().lower()
        if any(ch in v for ch in ("\r","\n","\x00")) or low.startswith(("javascript:","data:","vbscript:")):
            raise ValueError("Unsafe link")
        return v.strip() or None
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
    allowed={"color":ALLOWED_COLORS,"fill":ALLOWED_COLORS,"align":("left","center","right"),"valign":("top","middle","bottom"),"font":ALLOWED_FONTS,"number_format":("default","currency","percent","number")}
    out={}
    for k,choices in allowed.items():
        if k in style:
            if style[k] not in choices: raise ValueError("Invalid "+k)
            out[k]=style[k]
    for k in ("bold","italic","underline","strike","wrap"):
        if k in style:
            if type(style[k]) is not bool: raise ValueError("Invalid "+k)
            out[k]=style[k]
    for k,lo,hi in (("size",10,24),("decimals",0,4)):
        if k in style:
            if type(style[k]) is not int or not lo<=style[k]<=hi: raise ValueError("Invalid "+k)
            out[k]=style[k]
    return out

def clean_column_format(fmt):
    if not isinstance(fmt,dict): raise ValueError("Invalid format")
    color=fmt.get("color","default")
    fill=fmt.get("fill","default")
    align=fmt.get("align","left")
    valign=fmt.get("valign","middle")
    number_format=fmt.get("number_format","default")
    if color not in ALLOWED_COLORS or fill not in ALLOWED_COLORS or align not in ("left","center","right") or valign not in ("top","middle","bottom") or number_format not in ("default","currency","percent","number"):
        raise ValueError("Invalid format")
    out={"color":color,"align":align,"bold":fmt.get("bold") is True,"highlight":fmt.get("highlight") is True}
    if fill!="default": out["fill"]=fill
    if valign!="middle": out["valign"]=valign
    if fmt.get("italic") is True: out["italic"]=True
    if fmt.get("wrap") is True: out["wrap"]=True
    if number_format!="default": out["number_format"]=number_format
    if "decimals" in fmt and fmt["decimals"] is not None:
        if type(fmt["decimals"]) is not int or not 0<=fmt["decimals"]<=4: raise ValueError("Invalid decimals")
        out["decimals"]=fmt["decimals"]
    return out

def column_dependencies(cols,cfg,cid):
    return any(c.get("type")=="formula" and cid in (c["formula"]["a"],c["formula"]["b"]) for c in cols) or any(cid in (r["source"],r["target"]) for r in cfg.get("rules",[]))

def protect_locked(cols,before,after,manager):
    if manager: return
    for c in cols:
        if c.get("locked") and before.get(c["id"])!=after.get(c["id"]): raise PermissionError("Column is locked")
