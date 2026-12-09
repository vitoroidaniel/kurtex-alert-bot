"""Read-only repair expense aggregation from canonical case records."""
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta
from urllib.parse import quote

def amount_cents(value):
    if value is None or isinstance(value,bool): return None
    text=str(value).strip()
    if not re.fullmatch(r"(?:USD\s*)?\$?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?\s*(?:USD)?",text,re.I):return None
    try:
        n=Decimal(re.sub(r"USD|\$|,|\s","",text,flags=re.I))
        return int(n*100) if 0<=n<=10000000 else None
    except InvalidOperation:return None

def case_category(case, resolver=None):
    """Use the same category as Live Board, never a separate keyword taxonomy."""
    saved=str(case.get("issue_category") or "").strip()
    if saved:
        source=str(case.get("issue_category_source") or "").strip().lower()
        return saved, source if source in ("ai","manual") else "manual"
    if resolver:
        name,source=resolver(case)
        if str(name or "").strip():
            return str(name).strip(),source or "inferred"
    return "No issue category","missing"

def expense_test_case(case):
    """Exclude developer-marked tests and explicit dummy shop entries only.

    The reporting group, lane, suspect note and ordinary mechanical test
    terminology do not establish that a repair is fictitious.
    """
    if case.get("is_test") or case.get("is_testing"):
        return True
    # Exact placeholder labels only: never substring-match actual shop names
    # such as Test & Repair LLC or Testing and Diagnostics Center.
    shop = next((" ".join(str(case.get(key) or "").split()).casefold()
                 for key in ("shop_info", "shop", "shop_name")
                 if str(case.get(key) or "").strip()), "")
    return shop in {"test", "tests", "testing", "dummy", "test shop", "dummy shop"}

def expense_signals(rows):
    daily=defaultdict(lambda:{"cents":0,"count":0})
    units=defaultdict(lambda:{"cents":0,"count":0})
    for row in rows:
        day=daily[row["date"]]; day["cents"]+=row["cents"];day["count"]+=1
        if row["type"] in ("Truck","Trailer","Reefer") and row["unit"].strip().casefold() not in ("unknown","none","n/a","-","—",""):
            unit=units[(row["type"],row["unit"].strip().upper())];unit["cents"]+=row["cents"];unit["count"]+=1
    peak=max(daily.items(),key=lambda x:(x[1]["cents"],x[0]),default=None)
    equipment={}
    for kind in ("Truck","Trailer","Reefer"):
        matching=[(unit,stats) for (typ,unit),stats in units.items() if typ==kind]
        if matching:
            unit,stats=max(matching,key=lambda x:(x[1]["count"],x[1]["cents"],x[0]))
            equipment[kind]=dict(stats,unit=unit)
        else:equipment[kind]=None
    return {"peak_day":dict(peak[1],date=peak[0]) if peak else None,"equipment":equipment,
            "highest_repair":max(rows,key=lambda x:x["cents"],default=None),
            "active_days":len(daily)}

def summarize(cases,local_date,start,end,category_resolver=None,filters=None):
    rows=[]; seen=set(); undated=0
    for c in cases:
        if expense_test_case(c):continue
        cid=str(c.get("id") or c.get("full_id") or "")
        if not cid or cid in seen:continue
        seen.add(cid)
        if str(c.get("status") or "").lower()=="missed":continue
        day=local_date(c)
        try: date.fromisoformat(day)
        except (ValueError,TypeError):
            undated+=1
            continue
        if (start and day<start) or day>end:continue
        raw=c.get("amount")
        if raw is None or str(raw).strip()=="":raw=c.get("repair_amount")
        cents=amount_cents(raw)
        if cents is None or cents<=0:continue
        issue=str(c.get("issue_text") or c.get("description") or "")
        category_name,category_source=case_category(c,category_resolver)
        invoices=[]
        for a in c.get("workspace_attachments") or []:
            if not isinstance(a,dict) or not a.get("id") or a.get("category")!="proof" or a.get("proof_type") not in ("invoice","receipt"):continue
            invoices.append({"name":str(a.get("name") or "Invoice"),"url":"/api/workspace/cases/"+quote(cid,safe="")+"/attachments/"+quote(str(a["id"]),safe="")})
        rows.append({"id":cid,"date":day,"unit":str(c.get("unit_number") or "Unknown"),"type":str(c.get("vehicle_type") or "Unknown").title(),"shop":str(c.get("shop_info") or "Unknown"),"issue":issue[:240],"category":category_name,"category_source":category_source,"cents":cents,"invoices":invoices})
    rows.sort(key=lambda x:x["date"],reverse=True)
    filters = filters or {}
    options = {k: sorted({str(x[k]) for x in rows}, key=str.casefold) for k in ("type", "category", "shop")}
    def matches(row):
        for key in ("type", "category", "shop"):
            if filters.get(key) and str(row[key]).casefold() != str(filters[key]).casefold():
                return False
        if filters.get("search"):
            needle = str(filters["search"]).casefold()
            if needle not in " ".join(str(row.get(k, "")) for k in ("unit", "issue", "shop", "category", "type")).casefold():
                return False
        invoice = filters.get("invoice")
        if invoice == "with" and not row["invoices"]: return False
        if invoice == "without" and row["invoices"]: return False
        if filters.get("min_cents") is not None and row["cents"] < filters["min_cents"]: return False
        if filters.get("max_cents") is not None and row["cents"] > filters["max_cents"]: return False
        return True
    if filters:
        rows = [row for row in rows if matches(row)]
    priced=[x for x in rows if x["cents"] is not None]
    total=sum(x["cents"] for x in priced)
    def group(key):
        result=defaultdict(lambda:{"count":0,"cents":0,"priced":0})
        for x in rows:
            v=result[x[key]];v["count"]+=1
            if x["cents"] is not None:v["cents"]+=x["cents"];v["priced"]+=1
        return sorted([dict(v,label=k) for k,v in result.items()],key=lambda x:(-x["cents"],-x["count"]))
    trend=defaultdict(int)
    monthly=not start or (date.fromisoformat(end)-date.fromisoformat(start)).days>90
    for x in priced:trend[x["date"][:7] if monthly else x["date"]]+=x["cents"]
    repeated=defaultdict(lambda:{"count":0,"cents":0})
    for x in rows:
        if x["unit"]=="Unknown" or x["category_source"]=="missing":continue
        v=repeated[(x["type"],x["unit"],x["category"])];v["count"]+=1;v["cents"]+=x["cents"] or 0
    repeats=sorted([dict(v,label=" · ".join(k)) for k,v in repeated.items() if v["count"]>1],key=lambda x:(-x["count"],-x["cents"]))
    return {"rows":rows,"filter_options":options,"category_coverage":{"missing":sum(x["category_source"]=="missing" for x in rows),"categorized":sum(x["category_source"]!="missing" for x in rows)},"signals":expense_signals(priced),"total_cents":total,"priced":len(priced),"missing_amount":len(rows)-len(priced),"missing_invoice":sum(not x["invoices"] for x in priced if x["cents"]>0),"average_cents":round(total/len(priced)) if priced else None,"highest_cents":max((x["cents"] for x in priced),default=None),"undated":undated,"types":group("type"),"categories":group("category"),"units":group("unit"),"shops":group("shop"),"repeats":repeats,"trend":[{"label":k,"cents":v} for k,v in sorted(trend.items())]}

def report(cases,local_date,start,end,category_resolver=None,filters=None):
    current=summarize(cases,local_date,start,end,category_resolver,filters)
    current["period"]={"start":start,"end":end}
    current["filters"]=filters or {}
    current["previous"]=None
    if start:
        first=date.fromisoformat(start); last=date.fromisoformat(end)
        duration=(last-first).days+1
        prev_end=first-timedelta(days=1)
        prev_start=first-timedelta(days=duration)
        previous=summarize(cases,local_date,prev_start.isoformat(),prev_end.isoformat(),category_resolver,filters)
        current["previous"]={k:previous[k] for k in ("total_cents","priced","average_cents","highest_cents")}
        current["previous"]["start"]=prev_start.isoformat()
        current["previous"]["end"]=prev_end.isoformat()
    # Explicit zero buckets distinguish no repair costs from missing chart labels.
    if start and (date.fromisoformat(end)-date.fromisoformat(start)).days<=90:
        values={x["label"]:x["cents"] for x in current["trend"]}
        first=date.fromisoformat(start); last=date.fromisoformat(end)
        current["trend"]=[{"label":(first+timedelta(days=i)).isoformat(),"cents":values.get((first+timedelta(days=i)).isoformat(),0)} for i in range((last-first).days+1)]
    return current
