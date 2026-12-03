"""intelligence: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
import time
from collections import Counter
from datetime import datetime
from datetime import timedelta
from functools import lru_cache
from backend.core.app_time import chicago_now
from backend.core.app_time import chicago_timestamp
from backend.storage import case_store
from flask import jsonify
from flask import request
from flask import session


def register_intelligence(*,
    app,
    logger,
    path_ki_state_file,
    case_local_date,
    is_testing,
    load_cases,
    serialize_case,
    _current_allowed_pages,
    _cf_ai,
):
    def _ki_category(c):
        text=" ".join(str(c.get(k) or "") for k in ("issue_text","description","notes","report_text","comments")).lower()
        groups=[
            ("Tires & Wheel End",("tire","tyre","wheel","hub","bearing","seal")),
            ("Air & Suspension",("air bag","suspension","air leak","shock")),
            ("Brakes",("brake","abs")),
            ("Electrical & Battery",("electrical","battery","voltage","alternator","wiring")),
            ("Cooling System",("coolant","radiator","overheat","cooling")),
            ("Reefer System",("reefer","thermo king","carrier unit","temperature","setpoint")),
            ("Engine / Emissions",("engine","oil pressure","misfire","def","dpf")),
            ("Lighting",("light","lamp","headlight","marker")),
            ("Fuel System",("fuel","diesel","injector"))]
        return next((name for name,words in groups if any(w in text for w in words)),"Other")

    def _ki_date(c):
        try:
            value=case_local_date(c)
            return datetime.fromisoformat(value).date() if value else None
        except Exception:
            return None

    def _ki_case_id(c):
        return str(c.get("full_id") or c.get("id") or "")

    def build_kurtex_intelligence(cases):
        """Deterministic evidence engine. AI may explain findings elsewhere, never invent them."""
        cases=[c for c in cases if not is_testing(c)]
        today=chicago_now().date(); resolved={"done","resolved","closed"}
        def _ki_meta(group_cases):
            open_cnt=sum(1 for gc in group_cases if str(gc.get("status") or "").lower() not in resolved)
            dates=[_ki_date(gc) for gc in group_cases]
            latest=max((d for d in dates if d),default=None)
            return open_cnt,(latest.strftime("%b %d") if latest else "")
        recent_start=today-timedelta(days=13); prev_start=today-timedelta(days=27); prev_end=recent_start-timedelta(days=1)
        recent=[c for c in cases if _ki_date(c) and recent_start<=_ki_date(c)<=today]
        previous=[c for c in cases if _ki_date(c) and prev_start<=_ki_date(c)<=prev_end]
        findings=[]; case_tags={}
        def tag(case_ids, label, kind, finding_id):
            for cid in case_ids:
                if cid: case_tags.setdefault(cid,[]).append({"label":label,"kind":kind,"finding_id":finding_id})
        rc=Counter(_ki_category(c) for c in recent); pc=Counter(_ki_category(c) for c in previous)
        for cat,n in rc.items():
            old=pc.get(cat,0)
            if cat=="Other" or n<3 or n<old+2 or (old and n<old*2): continue
            related=[c for c in recent if _ki_category(c)==cat]; ids=[_ki_case_id(c) for c in related]
            units=sorted({str(c.get("unit_number") or "").strip() for c in related if str(c.get("unit_number") or "").strip()})
            pct=None if old==0 else round((n-old)/old*100)
            fid="emerging:"+cat.lower().replace(" ","-").replace("&","and").replace("/","-")
            severity="critical" if n>=8 and (old==0 or n>=old*3) else "elevated"
            evidence=f"{n} cases · {len(units)} units · " + ("new pattern vs previous 14 days" if old==0 else f"+{pct}% vs previous 14 days")
            open_cnt,latest_dt=_ki_meta(related)
            findings.append({"id":fid,"type":"emerging_problem","title":f"{cat} reports are increasing","category":cat,"severity":severity,"evidence":evidence,"summary":f"Kurtex found {n} {cat.lower()} cases in the last 14 days compared with {old} in the previous 14 days.","case_ids":ids,"units":units,"count":n,"previous_count":old,"open_count":open_cnt,"latest_date":latest_dt})
            tag(ids,"Emerging","emerging",fid)
        by_unit={}
        for c in cases:
            u=str(c.get("unit_number") or "").strip(); d=_ki_date(c)
            if u and d: by_unit.setdefault(u,[]).append((d,c))
        for unit,rows in by_unit.items():
            rows.sort(key=lambda x:x[0]); unit_recent=[c for d,c in rows if d>=today-timedelta(days=29)]
            if len(unit_recent)>=4:
                ids=[_ki_case_id(c) for c in unit_recent]; cats=Counter(_ki_category(c) for c in unit_recent if _ki_category(c)!="Other")
                fid="chronic:"+unit
                open_cnt,latest_dt=_ki_meta(unit_recent)
                findings.append({"id":fid,"type":"chronic_unit","title":f"Unit {unit} has frequent maintenance reports","category":cats.most_common(1)[0][0] if cats else "Multiple systems","severity":"elevated" if len(unit_recent)<6 else "critical","evidence":f"{len(unit_recent)} cases in the last 30 days","summary":f"Unit {unit} has returned {len(unit_recent)} times in the last 30 days. Review its case history for related failures.","case_ids":ids,"units":[unit],"count":len(unit_recent),"open_count":open_cnt,"latest_date":latest_dt})
                tag(ids,"Chronic unit","chronic",fid)
            for i,(d,c) in enumerate(rows):
                if str(c.get("status") or "").lower() in resolved: continue
                fam=_ki_category(c)
                if fam=="Other" or d<today-timedelta(days=30): continue
                prior=[(pd,p) for pd,p in rows[:i] if str(p.get("status") or "").lower() in resolved and _ki_category(p)==fam and 0<=(d-pd).days<=30]
                if not prior: continue
                pd,prior_case=prior[-1]; days=(d-pd).days; ids=[_ki_case_id(prior_case),_ki_case_id(c)]
                fid="repeat:"+unit+":"+fam.lower().replace(" ","-").replace("/","-")
                open_cnt,latest_dt=_ki_meta([prior_case,c])
                findings.append({"id":fid,"type":"repeat_repair","title":f"Unit {unit} returned with a similar issue","category":fam,"severity":"watch" if days>7 else "elevated","evidence":f"Returned {days} day{'s' if days!=1 else ''} after resolution","summary":f"A {fam.lower()} case on unit {unit} appeared {days} day{'s' if days!=1 else ''} after a similar case was resolved.","case_ids":ids,"units":[unit],"count":2,"open_count":open_cnt,"latest_date":latest_dt})
                tag(ids,"Repeat issue","repeat",fid)
        # De-duplicate repeated unit/category findings, keeping newest evidence.
        unique={}
        for f in findings: unique[f["id"]]=f
        findings=list(unique.values())
        rank={"critical":0,"elevated":1,"watch":2}
        findings.sort(key=lambda f:(rank.get(f["severity"],9),-f.get("count",0),f["title"]))
        return findings,case_tags

    def _load_ki_state():
        try:
            data=json.loads(path_ki_state_file().read_text(encoding="utf-8"))
            return data if isinstance(data,dict) else {}
        except Exception:return {}
    def _save_ki_state(data):
        tmp=path_ki_state_file().with_suffix(".tmp");tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8");tmp.replace(path_ki_state_file())

    @app.route("/api/kurtex_intelligence")
    def api_kurtex_intelligence():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        try:
            findings,_=build_kurtex_intelligence(load_cases()); state=_load_ki_state()
            for f in findings: f["state"]=state.get(f["id"],{}).get("state","new")
            return jsonify({"findings":findings,"generated_at":chicago_now().isoformat(),"source":"live case history"})
        except Exception:
            logger.exception("Kurtex Intelligence failed");return jsonify({"error":"Unable to build intelligence."}),500

    @app.route("/api/kurtex_intelligence/state",methods=["POST"])
    def api_kurtex_intelligence_state():
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        body=request.get_json(silent=True) or {}; fid=str(body.get("id") or "").strip(); value=str(body.get("state") or "").strip().lower()
        if not fid or value not in {"new","watching","acknowledged","investigating","resolved","dismissed"}: return jsonify({"error":"Invalid intelligence state."}),400
        state=_load_ki_state(); state[fid]={"state":value,"updated_at":chicago_now().isoformat(),"updated_by":(session.get("user") or {}).get("first_name","")}; _save_ki_state(state)
        return jsonify({"ok":True,"state":value})

    def _home_timestamp(value):
        try:
            return chicago_timestamp(value) if value else None
        except (TypeError, ValueError, OverflowError):
            return None


    def _home_case_active(case):
        return not case.get("closed_at") and str(case.get("status") or "open").lower() in {"open", "assigned", "reported", "missed"}


    def _home_case_attention(case, now):
        from backend.storage.case_store import is_maintenance_report
        if not _home_case_active(case):
            return None
        urgent = str(case.get("priority") or "normal").lower() in {"critical", "urgent", "high", "high priority"}
        missed = str(case.get("status") or "").lower() == "missed"
        waiting = not case.get("agent_id") and str(case.get("agent_name") or "").strip().lower() in {"", "вЂ”", "unassigned"}
        started = _home_timestamp(case.get("reported_at") or case.get("opened_at"))
        age = max(0, (now - started).total_seconds() / 3600) if started else None
        aging = is_maintenance_report(case) and age is not None and age >= 24
        if not (urgent or missed or waiting or aging):
            return None
        return {"attention_reason": "High priority" if urgent else "Missed case" if missed else "Awaiting assignment" if waiting else "Open over 24 hours",
                "age_hours": round(age, 1) if age is not None else None,
                "attention_tone": "urgent" if urgent or missed else "waiting",
                "attention_rank": 0 if urgent else 1 if missed else 2 if waiting else 3}


    @app.route("/api/home/briefing")
    def api_home_briefing():
        """A version-aware briefing cache avoids replaying full case histories on every poll."""
        actor = session.get("user")
        if not actor:
            return jsonify({"error": "unauthorized"}), 401
        if "cases" not in _current_allowed_pages():
            return jsonify({"error": "You do not have access to cases."}), 403
        from backend.storage.case_store import get_cases_version
        try:
            version = get_cases_version()
        except Exception:
            version = -1
        return jsonify(_cached_home_briefing(int(actor.get("id") or 0),
                                            str(actor.get("role") or ""), version,
                                            int(time.time() // 30)))


    @lru_cache(maxsize=64)
    def _cached_home_briefing(_user_id, _role, _case_version, _time_bucket):
        from backend.storage.case_store import is_maintenance_report
        cases = [c for c in load_cases() if not is_testing(c)]
        now = chicago_now()
        today = now.date()
        yesterday = today - timedelta(days=1)

        def on_date(value, day):
            dt = _home_timestamp(value)
            return bool(dt and dt.date() == day)

        reports = [c for c in cases if is_maintenance_report(c)]
        reported_today = sum(on_date(c.get("reported_at") or c.get("opened_at"), today) for c in reports)
        reported_yesterday = sum(on_date(c.get("reported_at") or c.get("opened_at"), yesterday) for c in reports)
        resolved_today = sum(str(c.get("status") or "").lower() in {"done", "resolved", "closed"}
                             and on_date(c.get("closed_at"), today) for c in cases)
        attention = []
        unassigned = 0
        high_priority = 0
        for c in cases:
            if not _home_case_active(c):
                continue
            priority = str(c.get("priority") or "normal").lower()
            urgent = priority in {"critical", "urgent", "high", "high priority"}
            waiting = not c.get("agent_id") and str(c.get("agent_name") or "").strip().lower() in {"", "вЂ”", "unassigned"}
            high_priority += int(urgent)
            unassigned += int(waiting)
            state = _home_case_attention(c, now)
            if not state:
                continue
            row = serialize_case(c)
            row.update(state)
            attention.append(((state["attention_rank"], -(state["age_hours"] or 0)), row))
        attention.sort(key=lambda item: item[0])

        events = []
        for c in cases:
            cid = str(c.get("id") or "")
            if not cid:
                continue
            seen = set()

            def add_event(kind, value, actor="", detail=""):
                dt = _home_timestamp(value)
                if not dt or dt > now or (kind, dt.isoformat()) in seen:
                    return
                seen.add((kind, dt.isoformat()))
                events.append({"id": cid + ":" + kind + ":" + dt.isoformat(), "case_id": cid,
                               "kind": kind, "at": dt.isoformat(), "actor": str(actor or ""),
                               "unit": str(c.get("unit_number") or ""),
                               "issue": str(c.get("issue_text") or c.get("description") or "Maintenance case")[:160],
                               "detail": str(detail or "")[:160]})

            history = [x for x in (c.get("workspace_history") or []) if isinstance(x, dict)]
            action_kinds = {"create": "reported", "edit": "updated", "close": "resolved"}
            recorded = set()
            for entry in history:
                kind = action_kinds.get(entry.get("action"))
                if kind and _home_timestamp(entry.get("created_at")):
                    recorded.add(kind)
                    add_event(kind, entry.get("created_at"), entry.get("author"))
            for entry in (c.get("workspace_notes") or []):
                if isinstance(entry, dict):
                    add_event("note", entry.get("created_at"), entry.get("author"), entry.get("text"))
            if is_maintenance_report(c):
                if "reported" not in recorded:
                    add_event("reported", c.get("reported_at") or c.get("opened_at"))
            else:
                add_event("opened", c.get("opened_at"))
            add_event("assigned", c.get("assigned_at"), detail=c.get("agent_name"))
            if "resolved" not in recorded and str(c.get("status") or "").lower() in {"done", "resolved", "closed"}:
                add_event("resolved", c.get("closed_at"), c.get("closed_by_name") or c.get("resolved_by"))
        events.sort(key=lambda entry: _home_timestamp(entry["at"]).timestamp(), reverse=True)
        today_iso = today.isoformat()
        recent = sorted((c for c in cases if case_local_date(c) == today_iso), key=lambda c: c.get("opened_at") or "", reverse=True)[:10]
        if not recent:
            recent = sorted(cases, key=lambda c: str(c.get("opened_at") or ""), reverse=True)[:10]
        return {"generated_at": now.isoformat(), "day": today_iso,
                        "metrics": {"reported": reported_today, "reported_previous": reported_yesterday,
                                    "active": sum(_home_case_active(c) and c.get("status") != "missed" for c in reports), "attention": len(attention),
                                    "resolved": resolved_today, "high_priority": high_priority, "unassigned": unassigned},
                        "attention": [row for _, row in attention[:6]], "activity": events[:8],
                        "recent_cases": [serialize_case(c) for c in recent]}


    @app.route("/api/home/agent-dashboard")
    def api_home_agent_dashboard():
        """Case data belonging to the current agent, used by their personal Home widgets."""
        if not session.get("user"):
            return jsonify({"error":"unauthorized"}), 401
        if "cases" not in _current_allowed_pages():
            return jsonify({"error":"forbidden"}), 403
        from backend.storage.case_store import is_maintenance_report
        user = session["user"]
        identity_ids = {str(user.get("id") or "").strip()}
        identity_names = {str(user.get(k) or "").strip().casefold() for k in ("username", "name", "full_name")}
        name = " ".join(str(user.get(k) or "").strip() for k in ("first_name", "last_name")).strip()
        identity_names.add(name.casefold())
        identity_names.discard("")
        def mine(case):
            if str(case.get("agent_id") or "").strip() in identity_ids and case.get("agent_id") is not None:
                return True
            return any(str(case.get(k) or "").strip().casefold() in identity_names
                       for k in ("agent_username", "agent_name") if case.get(k))
        all_cases = [c for c in load_cases() if not is_testing(c) and mine(c)]
        now = chicago_now()
        result = {}
        for key,delta in (("day",0),("week",6),("month",29)):
            threshold = (now.date()-timedelta(days=delta)).isoformat()
            relevant = [c for c in all_cases if str(case_local_date(c) or "") >= threshold]
            active = [c for c in relevant if _home_case_active(c)]
            attention = [c for c in active if _home_case_attention(c,now)]
            resolved = [c for c in relevant if str(c.get("status") or "").lower() in ("done","resolved","closed")]
            result[key] = {"total":len(relevant),"active":len(active),"attention":len(attention),"resolved":len(resolved)}
        active_cases = [c for c in all_cases if _home_case_active(c)]
        active_cases.sort(key=lambda c: str(c.get("opened_at") or ""),reverse=True)
        activity=[]
        for case in all_cases:
            for kind, key in (("reported","opened_at"),("updated","updated_at"),("resolved","closed_at")):
                stamp=case.get(key)
                if stamp:
                    dt=_home_timestamp(stamp)
                    if dt and dt <= now:
                        activity.append({"id":str(case.get("id") or "")+":"+kind,
                                         "case_id":str(case.get("id") or ""),"unit":str(case.get("unit_number") or ""),
                                         "kind":kind,"at":dt.isoformat(),
                                         "issue":str(case.get("issue_text") or case.get("description") or "Case update")[:160]})
        activity.sort(key=lambda row:row["at"],reverse=True)
        # Return only their own cases and the fields permitted by the existing case serializer.
        return jsonify({"metrics":result,"activity":activity[:8],
                        "active_cases":[serialize_case(c) for c in active_cases[:12]],
                        "total_active":len(active_cases),
                        "recent_cases":[serialize_case(c) for c in sorted(all_cases,key=lambda c:str(c.get("opened_at") or ""),reverse=True)[:12]],
                        "generated_at":now.isoformat()})

    @app.route("/api/preferences/home-notes", methods=["GET","PUT"])
    def api_home_notes():
        """Account-specific reminders; saved using the existing persistent preference store."""
        if not session.get("user"): return jsonify({"error":"unauthorized"}),401
        from backend.storage.preference_store import get_home_notes, save_home_notes
        uid = session["user"].get("id")
        if request.method == "GET": return jsonify({"notes":get_home_notes(uid)})
        body = request.get_json(silent=True) or {}
        notes = body.get("notes")
        if not isinstance(notes,list) or len(notes)>100: return jsonify({"error":"Invalid notes"}),400
        clean=[]
        for note in notes:
            if not isinstance(note,dict): return jsonify({"error":"Invalid note"}),400
            txt = str(note.get("text") or "").strip()
            if not txt or len(txt)>1500: return jsonify({"error":"Note text must be 1-1500 characters"}),400
            clean.append({"id":str(note.get("id") or "")[:80],"text":txt,"done":bool(note.get("done"))})
        save_home_notes(uid,clean)
        return jsonify({"ok":True,"notes":clean})

    @app.route("/api/home/ai-summary")
    def api_home_ai_summary():
        """Surface actionable fleet intelligence; never repeat Home KPI totals."""
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        try:
            cases=[c for c in load_cases() if not is_testing(c)]
            today=chicago_now().date()
            resolved={"done","resolved","closed"}

            def category(c):
                text=" ".join(str(c.get(k) or "") for k in ("issue_text","description","notes","report_text")).lower()
                groups=[
                    ("Tires & Wheel End",("tire","tyre","wheel","hub","bearing","seal")),
                    ("Air & Suspension",("air bag","suspension","air leak","shock")),
                    ("Brakes",("brake","abs")),
                    ("Electrical & Battery",("electrical","battery","voltage","alternator","wiring")),
                    ("Cooling System",("coolant","radiator","overheat","cooling")),
                    ("Reefer System",("reefer","thermo king","carrier unit","temperature","setpoint")),
                    ("Engine / Emissions",("engine","oil pressure","misfire","def","dpf")),
                    ("Lighting",("light","lamp","headlight","marker")),
                    ("Fuel System",("fuel","diesel","injector"))]
                return next((name for name,words in groups if any(w in text for w in words)),"Other")

            def dated(c):
                try:
                    d=case_local_date(c)
                    return datetime.fromisoformat(d).date() if d else None
                except Exception: return None

            # Emerging problems: recent 14 days versus the immediately preceding 14 days.
            recent_start=today-timedelta(days=13); previous_start=today-timedelta(days=27); previous_end=recent_start-timedelta(days=1)
            recent=[c for c in cases if dated(c) and recent_start<=dated(c)<=today]
            previous=[c for c in cases if dated(c) and previous_start<=dated(c)<=previous_end]
            rc,pc=Counter(category(c) for c in recent),Counter(category(c) for c in previous)
            emerging=[]
            for name,n in rc.items():
                old=pc.get(name,0)
                # Require real evidence: at least 3 recent cases and either +2 cases or >=2x prior volume.
                if name!="Other" and n>=3 and n>=old+2 and (old==0 or n>=old*2):
                    units=len({str(c.get("unit_number") or "").strip() for c in recent if category(c)==name and str(c.get("unit_number") or "").strip()})
                    emerging.append((n-old,n,name,old,units))
            emerging.sort(reverse=True)

            # Repair follow-up: same unit + problem family returned after a resolved case within 30 days.
            by_unit={}
            for c in cases:
                unit=str(c.get("unit_number") or "").strip()
                d=dated(c)
                if unit and d: by_unit.setdefault(unit,[]).append((d,c))
            followups=[]
            for unit,rows in by_unit.items():
                rows.sort(key=lambda x:x[0])
                for i,(d,c) in enumerate(rows):
                    if str(c.get("status") or "").lower() in resolved: continue
                    fam=category(c)
                    if fam=="Other": continue
                    prior=[(pd,p) for pd,p in rows[:i] if str(p.get("status") or "").lower() in resolved and category(p)==fam and 0 <= (d-pd).days <= 30]
                    if prior:
                        pd,p=prior[-1]; followups.append(((d-pd).days,d,unit,fam,c,p))
            followups.sort(key=lambda x:x[1],reverse=True)

            insights=[]
            if emerging:
                _,n,name,old,units=emerging[0]
                unit_text=f" across {units} units" if units else ""
                facts={"kind":"emerging_problem","category":name,"recent_14_days":n,"previous_14_days":old,"units":units}
                text=f"{name} reports increased to {n} in the last 14 days{unit_text}, compared with {old} in the previous 14 days."
                insights.append({"type":"emerging_problem","title":"Emerging problem","text":text,"meta":"Last 14 days vs previous 14 days","facts":facts})
            if followups:
                days,_,unit,fam,current,prior=followups[0]
                text=f"Unit {unit} has a new {fam.lower()} case {days} day{'s' if days!=1 else ''} after a similar case was resolved."
                insights.append({"type":"repair_followup","title":"Repair follow-up","text":text,"meta":"Possible repeat after a recent resolution","case_id":current.get("id") or current.get("full_id")})

            # AI may improve wording only; detection and numbers above remain deterministic.
            if insights:
                try:
                    facts=[{"type":x["type"],"title":x["title"],"text":x["text"],"meta":x["meta"]} for x in insights]
                    prompt=("Rewrite each maintenance insight for a fleet manager. Keep every number, unit, category and time period exactly as provided. "
                            "Do not add diagnoses, causes, recommendations, trends or facts. Return JSON only as an array of strings in the same order. Facts: "+json.dumps(facts,ensure_ascii=False))
                    raw=_cf_ai([{"role":"system","content":"You edit verified Kurtex fleet insights. Never invent information."},{"role":"user","content":prompt}],max_tokens=220,temperature=0.05).strip()
                    if raw.startswith("```"): raw=raw.strip("`").replace("json\n","",1).strip()
                    rewritten=json.loads(raw)
                    if isinstance(rewritten,list) and len(rewritten)==len(insights) and all(isinstance(x,str) and x.strip() for x in rewritten):
                        for item,text in zip(insights,rewritten): item["text"]=text.strip()
                except Exception as e:
                    logger.info("Kurtex Intelligence wording fallback: %s",e)
            return jsonify({"insights":insights[:2],"source":"live","generated_at":chicago_now().isoformat()})
        except Exception as e:
            logger.exception("home intelligence error: %s",e)
            return jsonify({"error":"Intelligence is temporarily unavailable."}),500

    return (
        _ki_category,
        _ki_date,
        _ki_case_id,
        build_kurtex_intelligence,
        _load_ki_state,
        _save_ki_state,
        api_kurtex_intelligence,
        api_kurtex_intelligence_state,
        _home_timestamp,
        _home_case_active,
        _home_case_attention,
        api_home_briefing,
        _cached_home_briefing,
        api_home_agent_dashboard,
        api_home_notes,
        api_home_ai_summary,
    )
