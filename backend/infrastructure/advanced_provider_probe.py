"""Dedicated no-business-data probe of real AI text, embeddings and parts enrichment."""
import json
import math
import os
import time
from backend.ai.workers_ai_client import WorkersAI
from backend.ai.knowledge_index import cloud_embeddings
from backend.ai.parts_ai_lookup import enrich_part_with_ai,normalize_part_number

def verify(ai,embed,enrich):
    checks={}
    def check(name,fn):
        started=time.monotonic()
        try:ok=fn() is True
        except Exception:ok=False
        checks[name]={"passed":ok,"ms":round((time.monotonic()-started)*1000,1)}
    def text():
        out=ai._cf_ai([{"role":"user","content":"Reply only KURTEX_ACCEPTANCE_OK"}],max_tokens=32,temperature=0)
        return isinstance(out,str) and "KURTEX_ACCEPTANCE_OK" in out
    def embeddings():
        vectors=embed(["Synthetic truck brake inspection training document.","Synthetic trailer inspection training document."])
        return isinstance(vectors,list) and len(vectors)==2 and all(len(v)==1024 and all(math.isfinite(x) for x in v) and abs(sum(x*x for x in v)-1)<.001 for v in vectors)
    def parts():
        draft=enrich(part_number="K041771BXW",name="automatic slack adjuster",manufacturer="Bendix",category="brakes",ai_fn=ai._cf_ai)
        return draft.get("ai_used") is True and normalize_part_number(draft["draft"].get("part_number",""))==normalize_part_number("K041771BXW") and bool(draft["draft"].get("summary"))
    check("ai_text",text)
    check("knowledge_embeddings",embeddings)
    check("parts_structured_enrichment",parts)
    return {"checks":checks,"passed":all(x["passed"] for x in checks.values()),"runtime_providers_verified":False,"scope":"synthetic provider contract requests only; no persistence, no visual registry, no production data"}

def main():
    if os.getenv("KURTEX_RUNTIME")!="advanced-provider-probe" or os.getenv("RAILWAY_SERVICE_NAME")!="kurtex-advanced-probe":
        raise RuntimeError("Dedicated one-shot private probe required")
    if any(os.getenv(k) for k in ("BOT_TOKEN","DATABASE_URL","KURTEX_DATABASE_URL","KURTEX_ARCHIVE_ADMIN_URL","KURTEX_S3_ACCESS_KEY","KURTEX_S3_SECRET_KEY")):
        raise RuntimeError("No production database, polling or object writer credentials")
    if os.getenv("PARTS_VISUAL_V2")!="0":raise RuntimeError("Disable persistent visual registry for this probe")
    ai=WorkersAI.from_environment()
    if not ai.configured():raise RuntimeError("AI provider unavailable")
    report=verify(ai,cloud_embeddings,enrich_part_with_ai)
    print("[ADVANCED PROVIDER PROBE] "+json.dumps(report,sort_keys=True),flush=True)
    if not report["passed"]:raise SystemExit(1)
if __name__=="__main__":main()
