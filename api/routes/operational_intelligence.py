"""Recurring issue, related case and part-case read endpoints."""
from collections import defaultdict
import re
from flask import jsonify, request, session

def register(app, logger, load_cases, fmt_dt, serialize_case, *, fail_closed=False):
    def _case_search_text(c):
        return " ".join(str(c.get(k) or "") for k in ("description","notes","issue_text","vehicle_type","unit_number","load_type")).lower()

    def _terms(text):
        stop={"the","and","for","with","from","that","this","truck","trailer","unit","driver","case","issue","was","are","not","but","has","have","had","into","out","too","very","need","needs","vehicle"}
        return {w for w in re.findall(r"[a-z0-9][a-z0-9_-]{2,}",(text or "").lower()) if w not in stop}

    @app.route("/api/recurring_problems")
    def api_recurring_problems():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        try:
            from backend.ai.fleet_expenses import case_total_cents
            cases=load_cases(); groups=defaultdict(list)
            active_statuses={"open","assigned","reported","missed"}
            for c in cases:
                unit=(c.get("unit_number") or "").strip()
                if not unit: continue
                words=_terms(_case_search_text(c))
                # stable operational buckets, only returned when supported by real case text
                buckets={
                  "Air / suspension":{"air","suspension","bag","spring","leak","pressure"},
                  "Brakes":{"brake","abs","chamber","slack"},
                  "Cooling / overheating":{"coolant","cooling","overheat","thermostat","radiator"},
                  "Electrical / starting":{"battery","starter","alternator","electrical","voltage","crank"},
                  "Reefer":{"reefer","temperature","temp","thermo","carrier","cooling"},
                  "Tires / wheel end":{"tire","wheel","hub","bearing","seal"},
                  "Aftertreatment":{"def","dpf","scr","regen","emission"},
                }
                for label,keys in buckets.items():
                    if words & keys: groups[(unit,label)].append(c)
            rows=[]
            for (unit,label),items in groups.items():
                if len(items)<2: continue
                dated=[x.get("opened_at") or "" for x in items if x.get("opened_at")]
                latest=max(dated) if dated else ""
                earliest=min(dated) if dated else ""
                vtype=next(((x.get("vehicle_type") or "").strip().lower() for x in items if (x.get("vehicle_type") or "").strip()), "")
                open_count=sum(1 for x in items if (x.get("status") or "").strip().lower() in active_statuses)
                cost_cents=0
                drivers=[]
                seen_drv=set()
                for x in sorted(items,key=lambda z:z.get("opened_at","") or "",reverse=True):
                    cost_cents+=case_total_cents(x)
                    drv=(x.get("report_driver") or x.get("driver_name") or "").strip()
                    if drv and drv.lower() not in {"-","—","n/a","none","unknown"} and drv.lower() not in seen_drv:
                        seen_drv.add(drv.lower()); drivers.append(drv)
                rows.append({
                    "unit":unit,
                    "vehicle_type":vtype,
                    "problem":label,
                    "count":len(items),
                    "open_count":open_count,
                    "first_date":fmt_dt(earliest) if earliest else "",
                    "latest":fmt_dt(latest) if latest else "",
                    "total_cost_cents":cost_cents,
                    "drivers":drivers[:3],
                    "cases":[serialize_case(x) for x in sorted(items,key=lambda z:z.get("opened_at","") or "",reverse=True)[:5]],
                })
            rows.sort(key=lambda x:(-x["open_count"],-x["count"],x["unit"]))
            return jsonify({"items":rows[:60]})
        except Exception as e:
            logger.error("recurring problems error: %s",e); return (jsonify(error="Historical data unavailable"),503) if fail_closed else jsonify({"items":[]})

    @app.route("/api/similar_cases")
    def api_similar_cases():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        cid=request.args.get("id","").strip(); query=request.args.get("q","").strip()
        try:
            cases=load_cases(); current=None
            if cid:
                current=next((c for c in cases if (c.get("id") or "")==cid or (c.get("id") or "").startswith(cid)),None)
                if current: query=_case_search_text(current)
            qterms=_terms(query)
            scored=[]
            for c in cases:
                if current is c: continue
                terms=_terms(_case_search_text(c)); overlap=qterms & terms
                if not overlap: continue
                score=len(overlap)/(max(1,len(qterms|terms))**0.5)
                if (current and current.get("unit_number") and c.get("unit_number")==current.get("unit_number")): score+=.35
                scored.append((score,c,sorted(overlap)[:6]))
            scored.sort(key=lambda x:x[0],reverse=True)
            return jsonify({"items":[{"score":round(sc,2),"matched":m,"case":serialize_case(c)} for sc,c,m in scored[:6]]})
        except Exception as e:
            logger.error("similar cases error: %s",e); return (jsonify(error="Historical data unavailable"),503) if fail_closed else jsonify({"items":[]})

    @app.route("/api/part_cases")
    def api_part_cases():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        q=request.args.get("q","").strip(); keys=_terms(q)
        try:
            rows=[]
            for c in load_cases():
                text=_case_search_text(c); hit=[k for k in keys if k in text]
                if hit: rows.append((len(hit),c,hit))
            rows.sort(key=lambda x:(-x[0],x[1].get("opened_at","") or ""),reverse=False)
            return jsonify({"items":[{"matched":h[:5],"case":serialize_case(c)} for _,c,h in rows[:30]]})
        except Exception as e:
            logger.error("part cases error: %s",e); return (jsonify(error="Historical data unavailable"),503) if fail_closed else jsonify({"items":[]})

    return (_case_search_text, _terms, api_recurring_problems, api_similar_cases, api_part_cases,)
