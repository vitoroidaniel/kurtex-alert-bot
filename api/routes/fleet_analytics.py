"""Fleet analytics, comparison and fleet intelligence endpoints."""
from collections import Counter
from datetime import datetime, timedelta
from flask import jsonify, request, session
from backend.storage import db as kurtex_db


def register(app, logger, DataUnavailable, get_data_dir, load_cases, fmt_dt, case_local_date, is_testing, chicago_now, *, cases_version=None):
    if cases_version is None:cases_version=lambda:kurtex_db.get_version("cases_version", get_data_dir())
    _TRENDS_CACHE = {}
    _COMPARISON_CACHE = {}


    def _trend_series(cases,start,days,resolved_status):
        """Cases per day (per week over long periods) for the small lines on the number cards."""
        from datetime import timedelta
        size=7 if days>60 else 1; count=-(-days//size); total=[0]*count; done=[0]*count
        for c in cases:
            try: i=(datetime.fromisoformat(case_local_date(c)).date()-start).days//size
            except (TypeError,ValueError): continue
            if 0<=i<count:
                total[i]+=1; done[i]+=str(c.get("status") or "").lower() in resolved_status
        return {"cases":total,"resolved":done}

    @app.route("/api/trends")
    def api_trends():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        if session["user"].get("role","agent") not in ("manager","admin","super_admin","developer"):
            return jsonify({"error":"This analytics tab is not available for your role."}),403
        from datetime import timedelta
        try:
            days=max(1,min(366,int(request.args.get("period","30"))))
            today=chicago_now().date()
            t_key=(str(get_data_dir()), cases_version(), today.isoformat(), days)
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
                hotspots.append({"label":u,"value":f"{n} cases","detail":f"{vt} · {k} · same problem reported {n} times"})
                if len(hotspots)>=7: break
            complete=max(0,len(cur)-incomplete)
            data_quality=[{"label":"Complete case records","value":complete,"detail":f"{round(complete/len(cur)*100) if cur else 0}% usable without cleanup"},{"label":"Incomplete / pending records","value":incomplete,"detail":"May reduce analytics confidence"},{"label":"Cases with unit number","value":sum(1 for c in cur if str(c.get('unit_number') or '').strip()),"detail":"Can be linked to unit history"}]
            insights=[]
            if hotspots: insights.append(f"{hotspots[0]['label']} has the clearest repeat problem: {hotspots[0]['detail']}.")
            if categories: insights.append(f"{categories[0]['label']} is the most common problem category with {categories[0]['value']} cases ({categories[0]['detail']}).")
            if aged: insights.append(f"{aged} open cases have been open for more than 7 days.")
            if incomplete: insights.append(f"{incomplete} reports are incomplete or pending and may need more information.")
            if not insights: insights=["No major repeat-problem or report-quality issue stands out in the selected period."]
            payload=dict(metrics=metrics,categories=categories,recurring_hotspots=hotspots,equipment_mix=equipment_mix,data_quality=data_quality,insights=insights,sample_size=len(cur),period=days,daily=_trend_series(cur,start,days,resolved_status))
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
            c_key=(str(get_data_dir()), cases_version(), today.isoformat(), days)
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
            for k in set(cc)|set(pc): category_change.append({"label":k,"value":cc[k],"detail":f"Previous {pc[k]} · {pct(cc[k],pc[k]):+d}%"})
            category_change=sorted(category_change,key=lambda x:abs(int(x['detail'].split()[-1].replace('%',''))),reverse=True)[:7]
            ce=Counter((str(c.get("vehicle_type") or "Unknown").title()) for c in cur); peq=Counter((str(c.get("vehicle_type") or "Unknown").title()) for c in prev); equipment_change=[]
            for k in set(ce)|set(peq): equipment_change.append({"label":k,"value":ce[k],"detail":f"Previous {peq[k]} · {pct(ce[k],peq[k]):+d}%"})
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
                top_issue = issues.most_common(1)[0][0] if issues else "—"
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
                top_issue = issues.most_common(1)[0][0] if issues else "—"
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

    return (api_trends, api_comparison, api_fleet_intelligence,)
