"""Bounded operator command for refreshing existing catalog visual galleries only."""
import argparse
import json
import time

from backend.ai import parts_visual_search
from backend.storage import parts_manual_store, parts_visual_store


def run(*, apply=False, limit=20, offset=0):
    items=parts_manual_store.list_parts()
    batch=items[offset:offset+limit]
    result={"selected":len(batch),"cached":0,"refreshed":0,"empty":0,"failed":0,"dry_run":not apply}
    for item in batch:
        pn,name,mfg=item["part_number"],item["name"],item["manufacturer"]
        if parts_visual_store.get_gallery(pn,name,mfg):
            result["cached"]+=1
            continue
        if not apply:
            continue
        try:
            urls=[s.get("url","") for s in item.get("sources",[]) if isinstance(s,dict)]
            photos=parts_visual_search.search(pn,name,mfg,item.get("photos",[]),source_urls=urls)
            result["refreshed" if photos else "empty"]+=1
        except Exception:
            result["failed"]+=1
        time.sleep(.3)
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description="Refresh existing Parts Manual visual galleries; does not change catalog identity, prices or technical data.")
    parser.add_argument("--apply",action="store_true",help="Perform external searches (default is dry run)")
    parser.add_argument("--limit",type=int,default=20)
    parser.add_argument("--offset",type=int,default=0)
    args=parser.parse_args()
    if not 1<=args.limit<=100 or args.offset<0:
        parser.error("Limit must be 1–100; offset nonnegative")
    if args.apply and not parts_visual_search.enabled():
        parser.error("Enable PARTS_VISUAL_V2 before applying")
    print(json.dumps(run(apply=args.apply,limit=args.limit,offset=args.offset)))
