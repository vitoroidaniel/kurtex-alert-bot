"""fleet: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import re
from collections import Counter
from collections import defaultdict
from datetime import datetime
from datetime import timedelta
from backend.core.app_time import chicago_now
from backend.core.case_snapshot import DataUnavailable
from backend.storage import db as kurtex_db
from flask import jsonify
from flask import request
from flask import session


def register_fleet(*,
    app,
    logger,
    data_dir,
    fmt_dt,
    case_local_date,
    is_testing,
    load_cases,
    serialize_case,
):
    @app.route("/api/unit")
    def api_unit():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        unit_number = request.args.get("unit","").strip()
        vtype = request.args.get("vtype","").strip().lower()
        if not unit_number: return jsonify({"error":"no unit"}), 400
        try:
            all_cases = load_cases()
            unit_cases = [c for c in all_cases if (c.get("unit_number") or "").strip() == unit_number]
            if vtype:
                unit_cases = [c for c in unit_cases if (c.get("vehicle_type") or "").strip().lower() == vtype]
            unit_cases.sort(key=lambda c: c.get("opened_at",""), reverse=True)
            total  = len(unit_cases)
            active = sum(1 for c in unit_cases if c.get("status") in ("open","assigned","reported","missed"))
            done   = sum(1 for c in unit_cases if c.get("status") == "done")
            missed = sum(1 for c in unit_cases if c.get("status") == "missed")
            issue_counts = Counter((c.get("issue_text","").strip() or "")[:60] for c in unit_cases if c.get("issue_text","").strip())
            return jsonify({
                "unit": unit_number,
                "vtype": (unit_cases[0].get("vehicle_type","") if unit_cases else ""),
                "total": total, "active": active, "done": done, "missed": missed,
                "top_issues": [{"issue": iss, "count": cnt} for iss, cnt in issue_counts.most_common(5)],
                "cases": [serialize_case(c) for c in unit_cases[:50]],
            })
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_unit error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500


    @app.route("/api/issue_search")
    def api_issue_search():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        q = request.args.get("q","").strip()
        vtype = request.args.get("vtype","").strip().lower()
        if not q: return jsonify({"error":"no query"}), 400
        try:
            import re
            def norm(value):
                return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
            needle = norm(q)
            if not needle: return jsonify({"error":"no query"}), 400
            all_cases = load_cases()
            matches = []
            searchable_fields = ("unit_number","issue_text","description","report_driver","driver","vehicle_type","status","full_id","id","part_number","replaced_part_numbers","error_code","resolution","notes")
            for c in all_cases:
                if not c.get("unit_number"): continue
                if vtype and (c.get("vehicle_type") or "").strip().lower() != vtype: continue
                values = [c.get(k, "") for k in searchable_fields]
                # Include simple/list/dict values so case history and imported metadata are searchable too.
                values.extend(v for k,v in c.items() if k not in searchable_fields and isinstance(v,(str,int,float)))
                haystacks = [norm(v) for v in values]
                unit_norm = norm(c.get("unit_number"))
                # Unit searches are forgiving: R168, r168 and 168 all resolve the same unit.
                unit_digits = re.sub(r"[^0-9]+", "", unit_norm)
                needle_digits = re.sub(r"[^0-9]+", "", needle)
                unit_match = needle in unit_norm or (needle_digits and needle_digits == unit_digits)
                if unit_match or any(needle in h for h in haystacks):
                    matches.append(c)
            from collections import defaultdict
            by_unit = defaultdict(lambda: {"cases": [], "vtype": ""})
            for c in matches:
                unit = (c.get("unit_number") or "").strip()
                ctype = (c.get("vehicle_type") or "").lower()
                by_unit[(unit, ctype)]["vtype"] = c.get("vehicle_type","")
                by_unit[(unit, ctype)]["cases"].append(c)
            results = []
            for (unit, _), d in by_unit.items():
                cases = sorted(d["cases"], key=lambda c: c.get("opened_at", ""), reverse=True)
                last = cases[0]
                results.append({"unit":unit,"vtype":d["vtype"],"count":len(cases),"last_seen":fmt_dt(last.get("opened_at")),"sample_issue":(last.get("issue_text") or last.get("description") or "")[:100]})
            results.sort(key=lambda x: (-x["count"], x["unit"].lower()))
            return jsonify({"query":q,"results":results,"total_matches":len(matches)})
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_issue_search error: {e}")
            return jsonify({"error":"Unable to load data. Please retry."}), 500


    _FLEET_CACHE = {"key": None, "payload": None}


    @app.route("/api/fleet")
    def api_fleet():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        try:
            cache_key = (str(data_dir()), kurtex_db.get_version("cases_version", data_dir()))
            if _FLEET_CACHE["key"] == cache_key and _FLEET_CACHE["payload"] is not None:
                return jsonify(_FLEET_CACHE["payload"])
            cases = [c for c in load_cases() if c.get("vehicle_type")]
            total         = len(cases)
            truck_count   = sum(1 for c in cases if c.get("vehicle_type") == "truck")
            trailer_count = sum(1 for c in cases if c.get("vehicle_type") == "trailer")
            reefer_count  = sum(1 for c in cases if c.get("vehicle_type") == "reefer")
            unit_counts   = Counter((c.get("unit_number","").strip(), c.get("vehicle_type","")) for c in cases if c.get("unit_number","").strip())
            truck_breakdowns = Counter(c.get("unit_number","").strip() for c in cases if c.get("vehicle_type") == "truck" and c.get("unit_number","").strip())
            driver_counts = Counter(c.get("report_driver","").strip() for c in cases if c.get("report_driver","").strip())
            issue_counts  = Counter((c.get("issue_text","").strip() or "")[:40] for c in cases if c.get("issue_text","").strip())
            load_counts   = Counter(c.get("load_type","").strip() for c in cases if c.get("load_type","").strip())
            latest_by_unit = {}
            active_by_unit = {}
            for c in sorted(cases, key=lambda x: x.get("opened_at","")):
                unit = c.get("unit_number","").strip()
                vtype = c.get("vehicle_type","").strip()
                if unit:
                    latest_by_unit[(unit, vtype)] = c
                    if c["status"] in ("open","assigned","reported","missed"): active_by_unit[(unit,vtype)] = c
            fleet_status = []
            active_statuses = {"open", "assigned", "reported", "missed"}
            for (unit, vtype), c in latest_by_unit.items():
                c = active_by_unit.get((unit,vtype), c)
                status = c.get("status") or "open"
                fleet_status.append({
                    "unit": unit,
                    "vtype": vtype,
                    "case_id": c.get("id",""),
                    "status": "active" if status in active_statuses else "repaired",
                    "case_status": status,
                    "issue": c.get("issue_text") or c.get("description") or "",
                    "driver": c.get("report_driver") or c.get("driver_name") or "",
                    "opened": fmt_dt(c.get("opened_at")),
                })
            active_units = sum(1 for x in fleet_status if x["status"] == "active")
            repaired_units = sum(1 for x in fleet_status if x["status"] == "repaired")
            fleet_status = sorted(
                fleet_status,
                key=lambda x: (x["status"] != "active", x["vtype"], x["unit"])
            )
            payload = {
                "total_reports": total, "truck_count": truck_count,
                "trailer_count": trailer_count, "reefer_count": reefer_count,
                "active_units": active_units,
                "repaired_units": repaired_units,
                "top_units":    [{"unit":u,"vtype":vt,"count":cnt} for (u,vt),cnt in unit_counts.most_common(10)],
                "top_broken_trucks": [{"unit":u,"vtype":"truck","count":cnt} for u,cnt in truck_breakdowns.most_common(10)],
                "top_drivers":  [{"unit":n,"vtype":"","count":cnt} for n,cnt in driver_counts.most_common(10)],
                "top_issues":   [{"unit":iss,"vtype":"","count":cnt} for iss,cnt in issue_counts.most_common(8)],
                "load_types":   [{"unit":lt,"vtype":"","count":cnt} for lt,cnt in load_counts.most_common(6)],
                "fleet_status": fleet_status,
            }
            _FLEET_CACHE["key"] = cache_key
            _FLEET_CACHE["payload"] = payload
            return jsonify(payload)
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_fleet error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500



    _TRENDS_CACHE = {}
    _COMPARISON_CACHE = {}


    @app.route("/api/trends")
    def api_trends():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        if session["user"].get("role","agent") not in ("manager","admin","super_admin","developer"):
            return jsonify({"error":"This analytics tab is not available for your role."}),403
        from datetime import timedelta
        try:
            days=max(1,min(366,int(request.args.get("period","30"))))
            today=chicago_now().date()
            t_key=(str(data_dir()), kurtex_db.get_version("cases_version", data_dir()), today.isoformat(), days)
            if t_key in _TRENDS_CACHE:
                return jsonify(_TRENDS_CACHE[t_key])
            cases=[c for c in load_cases() if not is_testing(c)]
            resolved_status={"done","resolved","closed"}
            def cat(c):
                t=" ".join(str(c.get(k) or "") for k in ("issue_text","description","notes")).lower()
                groups=[("Tires & Wheel End",("tire","wheel","hub","bearing","seal")),("Air & Suspension",("air bag","suspension","air leak","shock")),("Brakes",("brake","abs")),("Electrical & Battery",("electrical","battery","voltage","alternator","wiring")),("Cooling System",("coolant","radiator","overheat","cooling")),("Reefer System",("reefer","thermo king","carrier unit","temperature")),("Engine",("engine","oil pressure","misfire","def","dpf")),("Lighting",("light","lamp","headlight","marker")),("Fuel System",("fuel","diesel","injector"))]
                return next((n for n,ks in groups if any(k in t for k in ks)),"Other")
            start=today-timedelta(days=days-1); cur=[c for c in cases if start.isoformat()<=case_local_date(c)<=today.isoformat()]
            units={(str(c.get("unit_number") or "").strip(),str(c.get("vehicle_type") or "").lower()) for c in cur if str(c.get("unit_number") or "").strip()}
            pairs=Counter((str(c.get("unit_number") or "").strip(),cat(c)) for c in cur if str(c.get("unit_number") or "").strip())
            recurring={u for (u,_),n in pairs.items() if n>=2}; repeat=sum(max(0,n-1) for n in pairs.values())
            incomplete=sum(1 for c in cur if not str(c.get("issue_text") or c.get("description") or "").strip() or str(c.get("status") or "").lower() in ("incomplete","pending"))
            resolved=sum(1 for c in cur if str(c.get("status") or "").lower() in resolved_status)
            open_all=[c for c in cases if str(c.get("status") or "").lower() not in resolved_status]
            aged=0
            for c in open_all:
                try:
                    d=case_local_date(c); aged += bool(d and (today-datetime.fromisoformat(d).date()).days>=7)
                except Exception: pass
            metrics={"total":len(cur),"units":len(units),"recurring_units":len(recurring),"recurrence_rate":round(len(recurring)/len(units)*100) if units else 0,"repeat_problems":repeat,"repeat_case_share":round(repeat/len(cur)*100) if cur else 0,"resolved":resolved,"resolution_share":round(resolved/len(cur)*100) if cur else 0,"incomplete":incomplete,"incomplete_share":round(incomplete/len(cur)*100) if cur else 0,"open_backlog":len(open_all),"aged_open":aged}
            cats=Counter(cat(c) for c in cur); categories=[{"label":k,"value":v,"detail":f"{round(v/len(cur)*100) if cur else 0}% of selected-period cases"} for k,v in cats.most_common(7)]
            equipment=Counter((str(c.get("vehicle_type") or "Unknown").strip().title() or "Unknown") for c in cur)
            equipment_mix=[{"label":k,"value":v,"detail":f"{round(v/len(cur)*100) if cur else 0}% of case volume"} for k,v in equipment.most_common()]
            hotspots=[]
            for (u,k),n in sorted(pairs.items(),key=lambda x:x[1],reverse=True):
                if n<2: continue
                vt=next((str(c.get("vehicle_type") or "Unit").title() for c in cur if str(c.get("unit_number") or "").strip()==u),"Unit")
                hotspots.append({"label":u,"value":f"{n} cases","detail":f"{vt} В· {k} В· same problem reported {n} times"})
                if len(hotspots)>=7: break
            complete=max(0,len(cur)-incomplete)
            data_quality=[{"label":"Complete case records","value":complete,"detail":f"{round(complete/len(cur)*100) if cur else 0}% usable without cleanup"},{"label":"Incomplete / pending records","value":incomplete,"detail":"May reduce analytics confidence"},{"label":"Cases with unit number","value":sum(1 for c in cur if str(c.get('unit_number') or '').strip()),"detail":"Can be linked to unit history"}]
            insights=[]
            if hotspots: insights.append(f"{hotspots[0]['label']} has the clearest repeat problem: {hotspots[0]['detail']}.")
            if categories: insights.append(f"{categories[0]['label']} is the most common problem category with {categories[0]['value']} cases ({categories[0]['detail']}).")
            if aged: insights.append(f"{aged} open cases have been open for more than 7 days.")
            if incomplete: insights.append(f"{incomplete} reports are incomplete or pending and may need more information.")
            if not insights: insights=["No major repeat-problem or report-quality issue stands out in the selected period."]
            payload=dict(metrics=metrics,categories=categories,recurring_hotspots=hotspots,equipment_mix=equipment_mix,data_quality=data_quality,insights=insights,sample_size=len(cur),period=days)
            if len(_TRENDS_CACHE) > 24: _TRENDS_CACHE.clear()
            _TRENDS_CACHE[t_key] = payload
            return jsonify(payload)
        except Exception:
            logger.exception("Fleet analytics failed"); return jsonify({"error":"Unable to load fleet analytics."}),500

    @app.route("/api/comparison")
    def api_comparison():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        if session["user"].get("role","agent") not in ("manager","admin","super_admin","developer"):
            return jsonify({"error":"This management tab is not available for your role."}),403
        from datetime import timedelta
        try:
            days=max(1,min(366,int(request.args.get("period","30"))))
            today=chicago_now().date()
            c_key=(str(data_dir()), kurtex_db.get_version("cases_version", data_dir()), today.isoformat(), days)
            if c_key in _COMPARISON_CACHE:
                return jsonify(_COMPARISON_CACHE[c_key])
            cases=[c for c in load_cases() if not is_testing(c)]; start=today-timedelta(days=days-1); pe=start-timedelta(days=1); ps=pe-timedelta(days=days-1)
            cur=[c for c in cases if start.isoformat()<=case_local_date(c)<=today.isoformat()]; prev=[c for c in cases if ps.isoformat()<=case_local_date(c)<=pe.isoformat()]
            resolved_status={"done","resolved","closed"}
            def category(c):
                t=" ".join(str(c.get(k) or "") for k in ("issue_text","description","notes")).lower(); maps=[("Tires / Wheel",("tire","wheel","bearing","hub","seal")),("Air / Suspension",("air leak","suspension","air bag")),("Brakes",("brake","abs")),("Electrical",("battery","electrical","wiring","voltage")),("Cooling",("coolant","radiator","overheat")),("Reefer",("reefer","thermo king","temperature")),("Engine",("engine","dpf","def","oil pressure"))];return next((n for n,ks in maps if any(k in t for k in ks)),"Other")
            def snapshot(rows):
                us={str(c.get("unit_number") or "").strip() for c in rows if str(c.get("unit_number") or "").strip()}; pairs=Counter((str(c.get("unit_number") or "").strip(),category(c)) for c in rows if str(c.get("unit_number") or "").strip()); recurring={u for (u,_),n in pairs.items() if n>=2}; repeats=sum(max(0,n-1) for n in pairs.values()); res=sum(1 for c in rows if str(c.get("status") or "").lower() in resolved_status); inc=sum(1 for c in rows if not str(c.get("issue_text") or c.get("description") or "").strip() or str(c.get("status") or "").lower() in ("incomplete","pending")); return {"total":len(rows),"units":len(us),"recurring":recurring,"repeat":repeats,"resolved_pct":round(res/len(rows)*100) if rows else 0,"incomplete_pct":round(inc/len(rows)*100) if rows else 0}
            a,b=snapshot(cur),snapshot(prev)
            def pct(x,y): return (0 if not x else 100) if not y else round((x-y)/y*100)
            vals=[("Cases",a['total'],b['total'],"%","Total cases in each period."),("Units with cases",a['units'],b['units'],"%","Unique units with at least one case in each period."),("Units with repeat problems",len(a['recurring']),len(b['recurring']),"%","Units where the same problem category appeared at least twice."),("Repeated problems",a['repeat'],b['repeat'],"%","Additional cases for a repeated problem on the same unit."),("Resolved cases %",a['resolved_pct'],b['resolved_pct']," pp","Percentage of period cases marked resolved, done or closed."),("Incomplete reports %",a['incomplete_pct'],b['incomplete_pct']," pp","Percentage of cases missing useful issue information or marked incomplete/pending.")]
            rows=[]
            for l,x,y,u,help_text in vals:
                delta=(x-y) if u==" pp" else pct(x,y); rows.append({"label":l,"current":f"{x}%" if u==" pp" else x,"previous":f"{y}%" if u==" pp" else y,"delta":delta,"unit":u,"help":help_text})
            cc,pc=Counter(category(c) for c in cur),Counter(category(c) for c in prev); category_change=[]
            for k in set(cc)|set(pc): category_change.append({"label":k,"value":cc[k],"detail":f"Previous {pc[k]} В· {pct(cc[k],pc[k]):+d}%"})
            category_change=sorted(category_change,key=lambda x:abs(int(x['detail'].split()[-1].replace('%',''))),reverse=True)[:7]
            ce=Counter((str(c.get("vehicle_type") or "Unknown").title()) for c in cur); peq=Counter((str(c.get("vehicle_type") or "Unknown").title()) for c in prev); equipment_change=[]
            for k in set(ce)|set(peq): equipment_change.append({"label":k,"value":ce[k],"detail":f"Previous {peq[k]} В· {pct(ce[k],peq[k]):+d}%"})
            equipment_change=sorted(equipment_change,key=lambda x:x['value'],reverse=True)
            new=sorted(a['recurring']-b['recurring']); cleared=sorted(b['recurring']-a['recurring'])
            new_rows=[{"label":u,"value":"Repeat","detail":"Repeats a problem now, but did not in the previous period"} for u in new[:8]]; cleared_rows=[{"label":u,"value":"Clear","detail":"Repeated a problem previously, but not in the current period"} for u in cleared[:8]]
            insights=[f"Cases changed {pct(a['total'],b['total']):+d}%: {a['total']} now versus {b['total']} previously.",f"Units with repeat problems changed from {len(b['recurring'])} to {len(a['recurring'])}. {len(new)} are new repeat-problem units and {len(cleared)} no longer repeat a problem.",f"Repeated problems changed {pct(a['repeat'],b['repeat']):+d}%: {a['repeat']} now versus {b['repeat']} previously.",f"Incomplete reports are {a['incomplete_pct']}% of current cases versus {b['incomplete_pct']}% previously."]
            payload=dict(rows=rows,category_change=category_change,equipment_change=equipment_change,new_recurring=new_rows,cleared_recurring=cleared_rows,insights=insights,period=days)
            if len(_COMPARISON_CACHE) > 24: _COMPARISON_CACHE.clear()
            _COMPARISON_CACHE[c_key] = payload
            return jsonify(payload)
        except Exception:
            logger.exception("Management comparison failed");return jsonify({"error":"Unable to build comparison."}),500

    @app.route("/api/fleet_intelligence")
    def api_fleet_intelligence():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        try:
            all_cases = [c for c in load_cases() if not is_testing(c)]
            reported = [c for c in all_cases if c.get("vehicle_type")]
            # Top units with history
            from collections import defaultdict
            unit_data = defaultdict(lambda: {"cases":[], "vtype":""})
            for c in reported:
                unit = (c.get("unit_number") or "").strip()
                if not unit: continue
                unit_data[(unit, c["vehicle_type"].lower())]["vtype"] = c.get("vehicle_type","")
                unit_data[(unit, c["vehicle_type"].lower())]["cases"].append(c)
            top_units = []
            for (unit, _), data in unit_data.items():
                cases = data["cases"]
                total = len(cases)
                issues = Counter((c.get("issue_text") or "")[:50] for c in cases if c.get("issue_text"))
                top_issue = issues.most_common(1)[0][0] if issues else "вЂ”"
                last_case = max(cases, key=lambda c: c.get("opened_at",""))
                top_units.append({
                    "unit": unit, "vtype": data["vtype"], "total": total,
                    "top_issue": top_issue, "last_seen": fmt_dt(last_case.get("opened_at")),
                })
            top_units.sort(key=lambda x: -x["total"])
            # Top drivers
            driver_data = defaultdict(list)
            for c in reported:
                d = (c.get("report_driver") or "").strip()
                if d: driver_data[d].append(c)
            top_drivers = []
            for name, cases in driver_data.items():
                total = len(cases)
                issues = Counter((c.get("issue_text") or "")[:50] for c in cases if c.get("issue_text"))
                top_issue = issues.most_common(1)[0][0] if issues else "вЂ”"
                top_drivers.append({"name": name, "total": total, "top_issue": top_issue})
            top_drivers.sort(key=lambda x: -x["total"])
            return jsonify({
                "top_units": top_units[:50],
                "total_units": len(unit_data),
                "top_drivers": top_drivers[:20],
                "total_reports": len(reported),
            })
        except DataUnavailable:
            raise
        except Exception:
            logger.exception("Dashboard request failed")
            return jsonify({"error": "Unable to load data. Please retry."}), 500





    def _case_search_text(c):
        return " ".join(str(c.get(k) or "") for k in ("description","notes","issue_text","vehicle_type","unit_number","load_type")).lower()

    def _terms(text):
        stop={"the","and","for","with","from","that","this","truck","trailer","unit","driver","case","issue","was","are","not","but","has","have","had","into","out","too","very","need","needs","vehicle"}
        return {w for w in re.findall(r"[a-z0-9][a-z0-9_-]{2,}",(text or "").lower()) if w not in stop}

    @app.route("/api/recurring_problems")
    def api_recurring_problems():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        try:
            cases=load_cases(); groups=defaultdict(list)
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
                latest=max((x.get("opened_at") or "") for x in items)
                vtype=next(((x.get("vehicle_type") or "").strip().lower() for x in items if (x.get("vehicle_type") or "").strip()), "")
                rows.append({"unit":unit,"vehicle_type":vtype,"problem":label,"count":len(items),"latest":fmt_dt(latest),"cases":[serialize_case(x) for x in sorted(items,key=lambda z:z.get("opened_at","") or "",reverse=True)[:4]]})
            rows.sort(key=lambda x:(-x["count"],x["unit"]))
            return jsonify({"items":rows[:30]})
        except Exception as e:
            logger.error("recurring problems error: %s",e); return jsonify({"items":[]})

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
            logger.error("similar cases error: %s",e); return jsonify({"items":[]})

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
            logger.error("part cases error: %s",e); return jsonify({"items":[]})

    return (
        api_unit,
        api_issue_search,
        _FLEET_CACHE,
        api_fleet,
        _TRENDS_CACHE,
        _COMPARISON_CACHE,
        api_trends,
        api_comparison,
        api_fleet_intelligence,
        _case_search_text,
        _terms,
        api_recurring_problems,
        api_similar_cases,
        api_part_cases,
    )
