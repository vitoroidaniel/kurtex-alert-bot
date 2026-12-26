"""One-shot, private provider verification; never starts application writers or polling."""
import json
import os
import re
import time
from backend.infrastructure.native_providers import ObjectStore,TelegramProvider
from backend.ai.workers_ai_client import WorkersAI
from backend.ai.parts_ai_lookup import search_part_images
from backend.storage import attachment_bucket
from backend.infrastructure.redis_presence import RedisPresence

def verify(telegram,objects,ai,search,redis,expected_username):
    results={}
    def check(name,fn):
        started=time.monotonic()
        try:ok=fn() is True
        except Exception:ok=False
        results[name]={"passed":ok,"ms":round((time.monotonic()-started)*1000,1)}
    def identity():
        result=telegram.get_me()
        return type(result.get("id")) is int and result.get("username","").lower()==expected_username.lstrip("@").lower()
    def text():
        if not ai.configured():return False
        result=ai._cf_ai([{"role":"user","content":"Reply only with KURTEX_PROBE_OK."}],max_tokens=32,temperature=0)
        return isinstance(result,str) and "KURTEX_PROBE_OK" in result
    def parts():
        items,provider=search(part_number="K041771BXW",name="automatic slack adjuster",manufacturer="Bendix",limit=2)
        return isinstance(items,list) and bool(items) and bool(provider)
    check("telegram_identity",identity)
    check("object_bucket_head",objects.ready)
    check("ai_text_generation",text)
    check("parts_image_search",parts)
    check("redis_ping",lambda: bool(redis.client.ping()))
    return {"checks":results,"passed":all(x["passed"] for x in results.values()),"scope":"read-only provider connectivity and synthetic AI/search requests; no historical media access, object write or polling","runtime_providers_verified":False}

def main():
    if os.getenv("KURTEX_RUNTIME")!="provider-release-probe" or os.getenv("RAILWAY_SERVICE_NAME")!="kurtex-provider-probe":
        raise RuntimeError("Dedicated one-shot probe service required")
    if any(os.getenv(k) for k in ("BOT_TOKEN","DATABASE_URL","KURTEX_DATABASE_URL","KURTEX_ARCHIVE_ADMIN_URL")):
        raise RuntimeError("No polling token or database writer configuration allowed")
    if not attachment_bucket.enabled():raise RuntimeError("Explicit bucket configuration required")
    redis=RedisPresence(os.environ["KURTEX_REDIS_URL"],"provider-probe",private_only=True)
    objects=ObjectStore()
    try:
        report=verify(TelegramProvider(os.environ["KURTEX_TELEGRAM_API_TOKEN"]),objects,WorkersAI.from_environment(),search_part_images,redis,os.environ["KURTEX_BOT_USERNAME"])
        print("[PROVIDER RELEASE PROBE] "+json.dumps(report,sort_keys=True),flush=True)
        if not report["passed"]:raise SystemExit(1)
    finally:
        objects.client.close()
        redis.cache.close()

if __name__=="__main__":main()
