"""Read-only Parts Manual recovery inventory. Run on a COPY of the SQLite DB.

Usage: python scripts/audit_parts_recovery.py /path/to/copy.db [--backup /path/to/older-copy.db]
Reports counts and candidate IDs; never writes to either database.
Do not automatically restore conflicting identities or old prices.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3

FIELDS=("name","manufacturer","summary","location","compatibility","how_it_works",
        "recommended_action","keywords","estimated_price","price_quotes_json","oem_numbers_json",
        "specs_json","symptoms_json","checks_json","photos_json","sources_json")

def empty(key,value,pn):
    if value is None or str(value).strip() in ("","[]","{}"):
        return True
    if key=="name":
        return str(value).strip().casefold()==str(pn).strip().casefold()
    if key=="summary":
        return str(value).startswith(("Exact product identity not yet verified","No reliable exact-part evidence",
            "Identity confirmed by an agent","Product identity supported by supplier evidence. Technical details require"))
    return False

def load(path):
    uri=Path(path).resolve().as_uri()+"?mode=ro"
    with sqlite3.connect(uri,uri=True) as db:
        db.row_factory=sqlite3.Row
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        items={r["id"]:dict(r) for r in db.execute("SELECT * FROM parts_manual_items")}
        history=[]
        if "parts_identity_archive" in tables:
            for r in db.execute("SELECT part_id,original_json,reason,archived_at FROM parts_identity_archive ORDER BY id DESC"):
                try:
                    data=json.loads(r["original_json"])
                    if isinstance(data,dict):
                        history.append((r["part_id"],data,r["reason"],r["archived_at"]))
                except (TypeError,ValueError):
                    continue
        counts={t:db.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in (
            "parts_manual_photos","parts_visual_gallery","parts_deleted_photo_archive","parts_deleted_gallery_archive") if t in tables}
    return items,history,counts

def audit(current,backup=None):
    items,history,counts=load(current)
    candidates={}
    for ident,data,reason,stamp in history:
        candidates.setdefault(ident,[]).append((data,reason,stamp))
    if backup:
        old,_,_=load(backup)
        for ident,data in old.items():
            candidates.setdefault(ident,[]).append((data,"older snapshot",data.get("updated_at")))
    missing=[]
    partial=[]
    totals=Counter()
    for ident,versions in candidates.items():
        if ident not in items:
            missing.append({"id":ident,"part_number":versions[0][0].get("part_number"),"reason":versions[0][1]})
            continue
        now=items[ident]
        fields={}
        for data,reason,stamp in versions:
            if data.get("part_number_norm")!=now.get("part_number_norm"):
                continue
            for k in FIELDS:
                if k not in fields and empty(k,now.get(k),now.get("part_number")) and not empty(k,data.get(k),now.get("part_number")):
                    fields[k]={"source":reason,"archived_at":stamp}
        if fields:
            totals.update(fields.keys())
            partial.append({"id":ident,"part_number":now.get("part_number"),"fields":fields})
    return {"current_parts":len(items),"archived_versions":len(history),"media_counts":counts,
            "missing_record_candidates":missing,"missing_field_candidates":partial,"missing_field_totals":dict(totals),
            "warning":"Candidates require identity and freshness review; no changes made."}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("current")
    p.add_argument("--backup")
    args=p.parse_args()
    print(json.dumps(audit(args.current,args.backup),indent=2))
