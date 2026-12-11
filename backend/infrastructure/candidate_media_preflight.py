"""Read-only real candidate media inventory and bounded retrieval samples.

This does not replace the independently restored original-volume audit.
No file contents, references, provider credentials or database URLs are logged.
"""
import hashlib
import json
import os
import re
from urllib.parse import urlsplit
from backend.infrastructure.historical_media_audit import collect,AI_LIMIT,SUPPORT_LIMIT
from backend.infrastructure.native_providers import ObjectStore,TelegramProvider
from backend.infrastructure.postgres import Postgres

MAX_SAMPLE=10

def probe(refs,store,telegram):
    result={}
    for domain,prefix,limit in (("ai","ai-media/v1/",AI_LIMIT),("support","support/v1/",SUPPORT_LIMIT)):
        ids=sorted(refs[domain])
        checked=ids[:MAX_SAMPLE];valid=0;invalid=0
        for ident in checked:
            try:
                raw=store.read(prefix+ident,limit)
                if not raw or (domain=="ai" and hashlib.sha256(raw).hexdigest()!=ident):raise ValueError()
                valid+=1
            except Exception:invalid+=1
        result[domain]={"references":len(ids),"sampled":len(checked),"readable_checksum_verified":valid,"unavailable_or_invalid":invalid,"not_sampled":len(ids)-len(checked)}
    ids=sorted(refs["telegram"]);sample=ids[:MAX_SAMPLE];valid=0
    for ident in sample:
        try:
            data,_,_=telegram.download(ident)
            if not data:raise ValueError()
            valid+=1
        except Exception:pass
    result["telegram"]={"references":len(ids),"sampled":len(sample),"retrievable":valid,"unavailable_or_oversize":len(sample)-valid,"not_sampled":len(ids)-len(sample)}
    return {"domains":result,"scope":"retained real candidate reference counts and at most ten read-only samples per domain; no source-volume byte comparison","external_attachments_verified":False}

def main():
    if os.getenv("KURTEX_RUNTIME")!="candidate-media-preflight" or os.getenv("RAILWAY_SERVICE_NAME")!="kurtex-media-preflight":
        raise RuntimeError("Dedicated private preflight required")
    if any(os.getenv(k) for k in ("BOT_TOKEN","DATABASE_URL","KURTEX_ARCHIVE_ADMIN_URL")):raise RuntimeError("Writer or polling configuration forbidden")
    db=os.environ["KURTEX_CANDIDATE_DATABASE"]
    if not re.fullmatch(r"kurtex_rehearsal_[a-f0-9]{32}",db):raise RuntimeError("Retained rehearsal database required")
    url=urlsplit(os.environ["KURTEX_CANDIDATE_CONNECTION"])._replace(path="/"+db).geturl()
    with Postgres(url,private_only=True,min_size=1,max_size=1) as pg:
        with pg.transaction(read_only=True) as conn:
            row=conn.execute("SHOW default_transaction_read_only").fetchone()
            if row["default_transaction_read_only"]!="on":raise RuntimeError("Candidate must be read-only by default")
        issues={}
        refs=collect(pg,os.environ["KURTEX_NATIVE_IMPORT_ID"],os.environ["KURTEX_CANDIDATE_MANIFEST"],diagnostic_issues=issues)
    store=ObjectStore()
    try:
        report=probe(refs,store,TelegramProvider(os.environ["KURTEX_TELEGRAM_API_TOKEN"]))
        report["unsupported_telegram_entries"]=issues
        print("[CANDIDATE MEDIA PREFLIGHT] "+json.dumps(report,sort_keys=True),flush=True)
    finally:store.client.close()
if __name__=="__main__":main()
