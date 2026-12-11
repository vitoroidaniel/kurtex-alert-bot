"""One-shot live benchmark using the existing manager-verified identity registry.

No hardcoded production part list, no catalog mutations or gallery snapshots.
A persistent run identifier prevents repeat execution on container restarts.
"""
import json
import logging
import os
import time
from backend.storage.db import read_conn,write_tx

log=logging.getLogger(__name__)


def run():
    run_id=os.getenv("PARTS_ENGINE_BENCHMARK","").strip()[:64]
    if not run_id:
        return
    from backend.storage import parts_manual_store as parts,parts_intelligence_store as store
    from backend.ai import parts_ai_lookup as lookup,parts_providers as providers,parts_intelligence as intelligence,parts_engine_v3 as visual
    parts.init()
    with write_tx() as db:
        store.schema(db)
        if not db.execute("INSERT OR IGNORE INTO parts_benchmark_runs VALUES(?,?,?,?)",(run_id,"running","[]",int(time.time()))).rowcount:
            return
    results=[]
    try:
        with read_conn() as db:
            rows=[dict(r) for r in db.execute("""SELECT v.part_number_norm,v.name,COALESCE((SELECT p.part_number FROM parts_manual_items p WHERE p.part_number_norm=v.part_number_norm LIMIT 1),v.part_number_norm) AS part_number FROM parts_verified_identity v ORDER BY v.confirmed_at DESC,v.part_number_norm LIMIT 6""")]
        for row in rows:
            started=time.monotonic()
            pn,name=row["part_number"],row["name"]
            result={"part_number":pn,"expected":name}
            try:
                # Force a fresh Ceramic request; the same global daily quota applies.
                web,status=providers.cloudflare_web(pn+" truck part product catalog",force=True)
                result["cloudflare_status"]=status
                result["cloudflare_results"]=len(web)
                from backend.ai.parts.discovery import merge_results
                extra,provider=lookup.search_part_web(pn,"","")
                web=merge_results(pn,"",web+extra)
                result["provider"]=provider
                result["web_results"]=len(web)
                products=intelligence.collect(pn,"","",web,())
                identity=intelligence.resolve_identity(pn,products) or intelligence.corroborate_identity(pn,web)
                result["resolved_name"]=identity["name"] if identity else ""
                result["identity_match"]=lookup.component_identity_agrees(name,result["resolved_name"]) if identity else None
                review=[]
                photos=visual.search(pn,name,"",[],web,(),force=True,review=review,persist=False)
                result["photo_count"]=len(photos)
                result["review_count"]=len(review)
                result["price_count"]=len(intelligence.offers(products))
                result["sources"]=[p["source_url"] for p in photos if p.get("source_url")][:3]
            except Exception:
                log.exception("Parts benchmark item failed")
                result["error"]="lookup_failed"
            result["duration_ms"]=int((time.monotonic()-started)*1000)
            results.append(result)
            with write_tx() as db:
                db.execute("UPDATE parts_benchmark_runs SET results=?,updated=? WHERE run_id=?",(json.dumps(results),int(time.time()),run_id))
            log.warning("Parts benchmark result %s",json.dumps(result,ensure_ascii=True))
        state="complete"
    except Exception:
        log.exception("Parts benchmark failed")
        state="failed"
    with write_tx() as db:
        db.execute("UPDATE parts_benchmark_runs SET status=?,results=?,updated=? WHERE run_id=?",(state,json.dumps(results),int(time.time()),run_id))
    log.warning("Parts benchmark run=%s status=%s count=%d",run_id,state,len(results))
