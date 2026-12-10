"""Deterministic operational analytics shared by the native and legacy APIs."""
import re
from collections import Counter
from datetime import datetime,timedelta
from backend.core.app_time import chicago_now,chicago_timestamp,today_str,week_start_str,month_start_str
from backend.core.case_presentation import case_local_date,fmt_secs
from api.routes.reports import top_units_for

def norm_uname(u):
    return str(u or "").strip().lstrip("@").lower()

def duplicate_user_names(users):
    counts=Counter(str(u.get("name") or u.get("first_name") or "").strip().casefold() for u in users)
    return {k for k,v in counts.items() if k and v>1}

def matches_agent(case, user, duplicate_names=None):
    if user.get("id") and case.get("agent_id"):
        return str(case["agent_id"]) == str(user["id"])
    c_uname = norm_uname(case.get("agent_username"))
    u_uname = norm_uname(user.get("username"))
    if u_uname and c_uname:
        return c_uname == u_uname
    name = (user.get("name") or user.get("first_name") or "").strip().casefold()
    if not name or (case.get("agent_name") or "").strip().casefold() != name:
        return False
    # Prevent cross-attribution when two users share the same first name (e.g. two "Daniel"s)
    if c_uname and not u_uname:
        return False
    if case.get("agent_id") and not user.get("id"):
        return False
    if duplicate_names and name in duplicate_names:
        return False
    return True


def compute_stats(cases,users,is_testing):
    today = today_str(); wk = week_start_str(); mo = month_start_str()
    real = [c for c in cases if not is_testing(c)]
    tc = [c for c in real if case_local_date(c) == today]
    wc = [c for c in real if case_local_date(c) >= wk]
    mc = [c for c in real if case_local_date(c) >= mo]
    st = Counter(c.get("status","open") for c in tc)

    def lb(lst):
        cnt = Counter(c["agent_name"] for c in lst if c.get("agent_name") and c.get("status") in ("assigned","reported","done"))
        return [{"name":n,"count":v} for n,v in cnt.most_common(10)]

    user_id_by_name = {}
    try:
        for u in users:
            uid = str(u.get("id") or "").strip()
            if not uid:
                continue
            for key in (u.get("name"), u.get("first_name"), u.get("username")):
                k = str(key or "").strip().lstrip("@").casefold()
                if k and k not in user_id_by_name:
                    user_id_by_name[k] = uid
    except Exception:
        pass

    def agent_performance(lst):
        agents = {}
        for c in lst:
            name = (c.get("agent_name") or "").strip()
            if not name:
                continue
            aid = str(c.get("agent_id") or "").strip()
            if not aid:
                aid = user_id_by_name.get(name.casefold()) or user_id_by_name.get(norm_uname(c.get("agent_username")).casefold(), "")
            a = agents.setdefault(name, {"id": aid, "name": name, "handled": 0, "resolved": 0, "active": 0, "missed": 0, "reassigned": 0})
            if aid and not a.get("id"):
                a["id"] = aid
            a["handled"] += 1
            status = c.get("status") or "open"
            if status == "done": a["resolved"] += 1
            elif status in ("assigned", "reported", "open"): a["active"] += 1
            if status == "missed": a["missed"] += 1
            if c.get("reassigned"): a["reassigned"] += 1
        return sorted(agents.values(), key=lambda a: (-a["resolved"], -a["handled"], a["missed"], a["name"].lower()))

    def performance_summary(lst):
        perf = agent_performance(lst)
        return {
            "total": len(lst),
            "resolved": sum(1 for c in lst if c.get("status") == "done"),
            "active": sum(1 for c in lst if c.get("status") in ("open", "assigned", "reported")),
            "missed": sum(1 for c in lst if c.get("status") == "missed"),
            "reassigned": sum(1 for c in lst if c.get("reassigned")),
            "agents": perf,
        }

    def performance_trend(days):
        # Today needs more than a single point, otherwise a line chart renders as dots.
        # Use 2-hour Chicago-time buckets for Today; longer ranges remain daily.
        if days == 1:
            now = chicago_now()
            today_date = now.date()
            buckets = []
            for hour in range(0, 24, 2):
                bucket_start = hour
                bucket_end = hour + 2
                opened_count = 0
                resolved_count = 0
                for c in real:
                    opened = chicago_timestamp(c.get("opened_at")) if c.get("opened_at") else None
                    if opened and opened.date() == today_date and bucket_start <= opened.hour < bucket_end:
                        opened_count += 1
                    closed = chicago_timestamp(c.get("closed_at")) if c.get("closed_at") else None
                    if closed and closed.date() == today_date and bucket_start <= closed.hour < bucket_end:
                        resolved_count += 1
                label_hour = hour % 12 or 12
                suffix = "AM" if hour < 12 else "PM"
                buckets.append({"date": f"{label_hour} {suffix}", "total": opened_count, "resolved": resolved_count})
            return buckets
        end = chicago_now().date()
        start = end - timedelta(days=days - 1)
        buckets = []
        for i in range(days):
            d = start + timedelta(days=i)
            ds = d.isoformat()
            day_cases = [c for c in real if case_local_date(c) == ds]
            buckets.append({
                "date": d.strftime("%b %d"),
                "total": len(day_cases),
                "resolved": sum(1 for c in day_cases if c.get("status") == "done"),
                "missed": sum(1 for c in day_cases if c.get("status") == "missed"),
            })
        return buckets
    # Group resolution rates (all-time, min 3 cases to be meaningful)
    from collections import defaultdict
    grp_data = defaultdict(lambda: {"total":0,"done":0,"missed":0})
    for c in real:
        gn = c.get("group_name","Unknown") or "Unknown"
        grp_data[gn]["total"] += 1
        if c.get("status") == "done":   grp_data[gn]["done"] += 1
        if c.get("status") == "missed": grp_data[gn]["missed"] += 1
    group_stats = []
    for gn, d in grp_data.items():
        if d["total"] >= 1:
            rate = round(d["done"]/d["total"]*100) if d["total"] else 0
            group_stats.append({"name":gn,"total":d["total"],"done":d["done"],"missed":d["missed"],"rate":rate})
    group_stats.sort(key=lambda x: -x["total"])

    # Home cards use actual case records; one unit is counted once across its reports.
    # Counts describe units with recorded cases, not an external asset inventory.
    period_cases = {
        "day": [c for c in real if case_local_date(c) == today],
        "week": [c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=6)).isoformat()],
        "month": [c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=29)).isoformat()],
    }
    def fleet_card_period(lst):
        units = {(str(c.get("unit_number") or "").strip().casefold(),
                  str(c.get("vehicle_type") or "").strip().casefold())
                 for c in lst if str(c.get("unit_number") or "").strip()}
        active_agents = {str(c.get("agent_name") or "").strip().casefold()
                         for c in lst if str(c.get("agent_name") or "").strip()
                         and str(c.get("status") or "").lower() in ("open", "assigned", "reported")}
        statuses = Counter(str(c.get("status") or "open").lower() for c in lst)
        return {"unit_count": len(units), "active_agent_count": len(active_agents),
                "status_counts": {"resolved": statuses.get("done", 0)+statuses.get("resolved",0)+statuses.get("closed",0),
                                  "active": sum(statuses.get(x,0) for x in ("open", "assigned", "reported")),
                                  "missed": statuses.get("missed",0),
                                  "other": sum(v for k,v in statuses.items() if k not in ("done","resolved","closed","open","assigned","reported","missed"))}}
    home_periods = {key: fleet_card_period(value) for key,value in period_cases.items()}
    top_problem_units = top_units_for(real, 6)
    hashtags = re.findall(r'#\w+', " ".join(str(c.get("description") or "") for c in real).lower())
    rt = [c["response_secs"] for c in real if c.get("response_secs") is not None]
    avg = int(sum(rt)/len(rt)) if rt else 0
    payload = {
        "today": {"total":len(tc),"open":st.get("open",0),"assigned":st.get("assigned",0)+st.get("reported",0),"done":st.get("done",0),"missed":st.get("missed",0)},
        "week":  {"total":len(wc),"done":sum(1 for c in wc if c.get("status")=="done"),"missed":sum(1 for c in wc if c.get("status")=="missed")},
        "month": {"total":len(mc),"done":sum(1 for c in mc if c.get("status")=="done"),"missed":sum(1 for c in mc if c.get("status")=="missed")},
        "all_time": {"total":len(cases),"done":sum(1 for c in cases if c.get("status")=="done"),"avg_resp":fmt_secs(avg)},
        "leaderboard_day": lb(tc), "leaderboard_week": lb(wc), "leaderboard_month": lb(mc), "leaderboard_all": lb(real),
        "performance_day": performance_summary(tc),
        "performance_week": performance_summary([c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=6)).isoformat()]),
        "performance_month": performance_summary([c for c in real if case_local_date(c) >= (chicago_now().date()-timedelta(days=29)).isoformat()]),
        "performance_trend_day": performance_trend(1),
        "performance_trend_week": performance_trend(7),
        "performance_trend_month": performance_trend(30),
        "top_groups": group_stats[:6],
        "top_problem_units": top_problem_units,
        "top_problem_units_day": top_units_for(tc, 6),
        "top_problem_units_week": top_units_for(wc, 6),
        "top_problem_units_month": top_units_for(mc, 6),
        "top_problem_units_all": top_problem_units,
        "top_words": [{"word":w,"count":v} for w,v in Counter(hashtags).most_common(15)],
        "home_periods": home_periods,
        "reassigned_count": sum(1 for c in cases if c.get("reassigned")),
    }
    return payload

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

def build_kurtex_intelligence(cases,is_testing):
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


