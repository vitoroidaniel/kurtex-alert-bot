"""Read-only historical media verification for an explicitly pinned rehearsal.

The media manifest must be made from a separately restored, immutable volume
copy. The audit never uploads files, changes database rows, or promotes a candidate.
Only aggregate counts and evidence digests may be printed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from psycopg import sql
from backend.infrastructure.ai_domain_migration import references
from backend.infrastructure.native_providers import ObjectStore, TelegramProvider, SUPPORT_KEY, DIGEST
from backend.infrastructure.postgres import Postgres
from backend.infrastructure.media_layout import KINDS,KNOWLEDGE_KEY,directory

FILE_ID=re.compile(r"[A-Za-z0-9_-]{1,512}")

def case_refs(raw,issues=None):
    from backend.core.telegram_media_reference import parse
    def reject(reason):
        if issues is None:raise ValueError("Unsupported historical Telegram reference")
        issues[reason]=issues.get(reason,0)+1
    case=json.loads(raw)
    if not isinstance(case,dict):
        reject("non_object_case");return
    media=case.get("media") or []
    if not isinstance(media,list):
        reject("non_list_media");return
    for item in media:
        try:kind,fid=parse(item)
        except ValueError as exc:
            reason=str(exc)
            reject(reason)
            if issues is not None and reason=="invalid_file_id":
                # Aggregate only structural information; never log IDs, URLs,
                # paths, filenames, content or case identifiers.
                if isinstance(item,(list,tuple)) and len(item)>=2:
                    label,value=item[:2]
                elif isinstance(item,dict):
                    label=item.get("type") or item.get("kind")
                    value=item.get("file_id") or item.get("id")
                else:label=value=None
                known=("photo","video","document","local","workspace","attachment","file","image","url","link","audio","voice","text","none")
                tag=label.lower() if isinstance(label,str) and label.lower() in known else "other"
                if value is None or value=="":shape="empty"
                elif not isinstance(value,str):shape="non_string"
                elif value.startswith(("https://","http://")):shape="url"
                elif "/" in value or "\\" in value:shape="path_like"
                elif len(value)>512:shape="oversized"
                else:shape="non_token"
                key="invalid_"+tag+"_"+shape
                issues[key]=issues.get(key,0)+1
            continue
        if kind=="attachment" and issues is not None:
            issues["generic_download_entries"]=issues.get("generic_download_entries",0)+1
        # Even unfamiliar labels must pass actual Telegram retrieval.
        yield fid

def collect(pg,import_id,manifest_sha,*,diagnostic_issues=None):
    if not re.fullmatch(r"[a-f0-9]{32}",import_id) or not DIGEST.fullmatch(manifest_sha):
        raise ValueError("Exact candidate identity required")
    refs={"ai":set(),"support":set(),"knowledge":set(),"telegram":set()}
    core="kurtex_core_"+import_id;domain="kurtex_domain_"+import_id;ai="kurtex_ai_"+import_id
    with pg.transaction(read_only=True) as c:
        c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        name=c.execute("SELECT current_database() AS name").fetchone()["name"]
        if not re.fullmatch(r"kurtex_rehearsal_[a-f0-9]{32}",name):raise RuntimeError("Only retained rehearsal database is allowed")
        row=c.execute("SELECT report FROM public.kurtex_candidate_evidence WHERE id=1").fetchone()
        r=row["report"] if row else {}
        if r.get("database")!=name or r.get("import_id")!=import_id or r.get("manifest_sha256")!=manifest_sha or r.get("exact_rows_verified") is not True or r.get("application_ready") is not False:
            raise RuntimeError("Candidate evidence mismatch")
        for row in c.execute(sql.SQL("SELECT chats FROM {}").format(sql.Identifier(ai,"chat_users"))):
            refs["ai"].update(references(row["chats"]))
        row=c.execute(sql.SQL("SELECT data_json FROM {} WHERE key=%s").format(sql.Identifier(core,"kv_state")),("document:ai-maintenance-knowledge",)).fetchone()
        for item in json.loads(row["data_json"]) if row else ():
            name=item.get("file")
            if not name:continue
            if not KNOWLEDGE_KEY.fullmatch(str(name)):raise ValueError("Invalid knowledge file key")
            refs["knowledge"].add(name)
        for table,key in (("bot_feedback_messages","local_file_key"),("feedback_private_notes","file_key")):
            for row in c.execute(sql.SQL("SELECT {} AS key FROM {} WHERE coalesce({},'')<>''").format(sql.Identifier(key),sql.Identifier(core,table),sql.Identifier(key))):
                if not SUPPORT_KEY.fullmatch(row["key"]):raise ValueError("Invalid support file key")
                refs["support"].add(row["key"])
        for row in c.execute(sql.SQL("SELECT telegram_file_id AS key FROM {} WHERE coalesce(telegram_file_id,'')<>'' AND coalesce(local_file_key,'')=''").format(sql.Identifier(core,"bot_feedback_messages"))):
            if not FILE_ID.fullmatch(row["key"]):raise ValueError("Invalid Telegram support file reference")
            refs["telegram"].add(row["key"])
        for table,column in (("cases","data_json"),("case_recycle_bin","snapshot_json")):
            for row in c.execute(sql.SQL("SELECT {} AS raw FROM {}").format(sql.Identifier(column),sql.Identifier(domain,table))):
                refs["telegram"].update(case_refs(row["raw"],diagnostic_issues))
    return refs

def load_manifest(path,expected_sha,snapshot_sha):
    raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=expected_sha:raise ValueError("Media manifest digest mismatch")
    value=json.loads(raw)
    if value.get("snapshot_manifest_sha256")!=snapshot_sha or value.get("format")!=1:
        raise ValueError("Media copy is not bound to the candidate snapshot")
    entries={}
    for row in value["files"]:
        key=row["path"];parts=key.split("/")
        if len(parts)!=2 or parts[0] not in KINDS or not KINDS[parts[0]].pattern.fullmatch(parts[1]):
            raise ValueError("Invalid media manifest path")
        if key in entries or not DIGEST.fullmatch(row["sha256"]) or type(row["size"]) is not int or row["size"]<0:
            raise ValueError("Invalid media receipt")
        entries[key]=row
    return entries

def local_bytes(root,key,receipt,limit):
    folder,name=key.split("/")
    path=directory(root,folder)/name
    if root.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():raise FileNotFoundError("Original missing")
    if receipt is None:raise LookupError("Original receipt missing")
    if receipt["size"]>limit or path.stat().st_size!=receipt["size"]:raise ValueError("Original size mismatch")
    with path.open("rb") as handle:raw=handle.read(limit+1)
    if len(raw)!=receipt["size"] or hashlib.sha256(raw).hexdigest()!=receipt["sha256"]:raise ValueError("Original checksum mismatch")
    return raw

def verify(refs,root,receipts,store,telegram=None):
    counts={};ledger=hashlib.sha256()
    for folder,(domain,prefix,limit,*_) in KINDS.items():
        result={"referenced":len(refs[domain]),"matched":0,"source_missing_or_invalid":0,"destination_missing_or_invalid":0}
        for ident in sorted(refs[domain]):
            key=folder+"/"+ident
            try:
                raw=local_bytes(root,key,receipts.get(key),limit)
                if domain=="ai" and hashlib.sha256(raw).hexdigest()!=ident:raise ValueError("AI digest mismatch")
            except (OSError,ValueError,LookupError):
                result["source_missing_or_invalid"]+=1;continue
            try:
                destination=store.read(prefix+ident,limit)
                if destination!=raw:raise ValueError("Destination mismatch")
            except Exception:
                result["destination_missing_or_invalid"]+=1;continue
            result["matched"]+=1
            ledger.update((domain+":"+ident+":"+hashlib.sha256(raw).hexdigest()+"\n").encode())
        counts[domain]=result
    result={"referenced":len(refs["telegram"]),"retrievable":0,"unavailable_or_oversize":0,"not_checked":0}
    for ident in sorted(refs["telegram"]):
        if telegram is None:
            result["not_checked"]+=1;continue
        try:
            raw,_,_=telegram.download(ident)
            if not isinstance(raw,bytes) or not raw:raise ValueError("Empty Telegram media")
            result["retrievable"]+=1
            ledger.update(("telegram:"+hashlib.sha256(ident.encode()).hexdigest()+":"+hashlib.sha256(raw).hexdigest()+"\n").encode())
        except Exception:result["unavailable_or_oversize"]+=1
    counts["telegram"]=result
    return {"domains":counts,"ledger_sha256":ledger.hexdigest(),
            "originals_exact":all(counts[d]["matched"]==counts[d]["referenced"] for d in ("ai","support","knowledge")),
            "telegram_access_verified":result["retrievable"]==result["referenced"],
            "scope":"AI/support/knowledge exact source-to-bucket bytes; Telegram retrievability only; workspace originals and remaining volume files separate",
            "external_attachments_verified":False}

def main():
    if os.getenv("KURTEX_RUNTIME")!="historical-media-audit":raise RuntimeError("Explicit read-only audit role required")
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--copy",type=Path,required=True)
    p.add_argument("--media-manifest",type=Path,required=True)
    p.add_argument("--media-manifest-sha",required=True)
    p.add_argument("--snapshot-sha",required=True)
    p.add_argument("--import-id",required=True)
    p.add_argument("--check-telegram",action="store_true")
    a=p.parse_args()
    url=os.environ["KURTEX_MEDIA_AUDIT_DATABASE_URL"]
    if not re.fullmatch(r"/kurtex_rehearsal_[a-f0-9]{32}",urlsplit(url).path):raise RuntimeError("Rehearsal database required")
    receipts=load_manifest(a.media_manifest,a.media_manifest_sha,a.snapshot_sha)
    with Postgres(url,private_only=True) as pg:refs=collect(pg,a.import_id,a.snapshot_sha)
    telegram=TelegramProvider(os.environ["KURTEX_TELEGRAM_API_TOKEN"]) if a.check_telegram else None
    result=verify(refs,a.copy,receipts,ObjectStore(),telegram)
    print("[HISTORICAL MEDIA AUDIT] "+json.dumps(result,sort_keys=True),flush=True)
    if not result["originals_exact"] or not result["telegram_access_verified"]:raise SystemExit(1)

if __name__=="__main__":main()
