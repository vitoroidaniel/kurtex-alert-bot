"""Read-only repair expense aggregation from canonical case records."""
import re
import uuid
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta
from urllib.parse import quote

EXPENSE_TYPES = (
    "Road service",
    "Towing",
    "Shop repair",
    "Parts",
    "Tires",
    "Diagnostics",
    "Other",
)

_EXPENSE_TYPE_ALIASES = {
    "road service": "Road service",
    "roadside": "Road service",
    "roadside assistance": "Road service",
    "roadside service": "Road service",
    "towing": "Towing",
    "tow": "Towing",
    "shop repair": "Shop repair",
    "shop": "Shop repair",
    "repair": "Shop repair",
    "parts": "Parts",
    "part": "Parts",
    "tires": "Tires",
    "tire": "Tires",
    "diagnostics": "Diagnostics",
    "diagnostic": "Diagnostics",
    "other": "Other",
}

MAX_CASE_EXPENSES = 50
MAX_AMOUNT_USD = Decimal("10000000")

MAX_EXPENSE_TYPE_LEN = 64

def normalize_expense_type(raw, *, allowed_types=None, preserve_unknown=False):
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"\s+", " ", raw.strip())
    if not cleaned or len(cleaned) > MAX_EXPENSE_TYPE_LEN:
        return None
    key = cleaned.casefold()
    if allowed_types is not None:
        allowed_map = {}
        for item in allowed_types:
            if not isinstance(item, str):
                continue
            label = re.sub(r"\s+", " ", item.strip())
            if label and len(label) <= MAX_EXPENSE_TYPE_LEN:
                allowed_map.setdefault(label.casefold(), label)
        if key in allowed_map:
            return allowed_map[key]
        alias = _EXPENSE_TYPE_ALIASES.get(key)
        if alias and alias.casefold() in allowed_map:
            return allowed_map[alias.casefold()]
        return cleaned if preserve_unknown else None
    alias = _EXPENSE_TYPE_ALIASES.get(key)
    if alias:
        return alias
    return cleaned if preserve_unknown else None

def _parse_decimal_amount(value, *, strict=False):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    if strict:
        clean = re.sub(r"^\$\s*", "", text).replace(",", "").strip()
        if not clean:
            return None
        try:
            n = Decimal(clean)
        except InvalidOperation:
            raise ValueError("Enter a valid expense amount (for example, 125.50).")
        if not n.is_finite() or n < 0 or n > MAX_AMOUNT_USD or n.as_tuple().exponent < -2:
            raise ValueError("Expense amount must be between 0 and 10000000 with up to 2 decimals.")
        return n.quantize(Decimal("0.01"))
    cents = amount_cents(text)
    if cents is None:
        return None
    return (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))

def normalize_expenses(raw_expenses, *, strict=False, allowed_types=None):
    """Validate and normalize itemized repair shops & expenses for a case."""
    if raw_expenses is None:
        return []
    if not isinstance(raw_expenses, list):
        if strict:
            raise ValueError("Expenses must be a list of items.")
        return []
    if strict and len(raw_expenses) > MAX_CASE_EXPENSES:
        raise ValueError(f"A case can have at most {MAX_CASE_EXPENSES} expense items.")
    items = []
    total = Decimal("0.00")
    seen_ids = set()
    for entry in raw_expenses[:MAX_CASE_EXPENSES]:
        if not isinstance(entry, dict):
            if strict:
                raise ValueError("Each expense item must include a type, shop info, or amount.")
            continue
        raw_shop = entry.get("shop")
        if raw_shop is None:
            raw_shop = entry.get("shop_info", "")
        if not isinstance(raw_shop, str):
            if strict:
                raise ValueError("Shop / repair info must be text.")
            raw_shop = str(raw_shop or "")
        shop_text = raw_shop.strip()
        if strict and len(shop_text) > 500:
            raise ValueError("Each shop / repair info entry must be 500 characters or fewer.")
        shop_text = shop_text[:500]
        raw_amount = entry.get("amount")
        amount_text = "" if raw_amount is None else str(raw_amount).strip()
        # Only an explicit selection can create an unpriced type-only row.
        type_only = not amount_text and not shop_text
        if type_only and (entry.get("type_only") is not True or not str(entry.get("type") or "").strip()):
            continue
        amt_str = ""
        if amount_text:
            dec = _parse_decimal_amount(amount_text, strict=strict)
            if dec is None:
                if strict:
                    raise ValueError("Enter a valid expense amount (for example, 125.50).")
                continue
            total += dec
            if strict and total > MAX_AMOUNT_USD:
                raise ValueError("Combined repair expenses cannot exceed $10,000,000.00.")
            amt_str = f"{dec:.2f}"
        raw_type = entry.get("type")
        etype = normalize_expense_type(raw_type, allowed_types=allowed_types, preserve_unknown=not strict)
        if not etype:
            if strict and raw_type not in (None, ""):
                raise ValueError("Choose a valid expense type.")
            etype = "Shop repair" if shop_text else "Other"
        raw_id = str(entry.get("id") or "").strip()
        if raw_id and re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", raw_id) and raw_id not in seen_ids:
            eid = raw_id
        else:
            eid = f"exp_{uuid.uuid4().hex[:8]}"
            while eid in seen_ids:
                eid = f"exp_{uuid.uuid4().hex[:8]}"
        seen_ids.add(eid)
        item = {"id": eid, "type": etype, "shop": shop_text, "amount": amt_str}
        if type_only:
            item["type_only"] = True
        items.append(item)
    return items

def expenses_total_str(expenses):
    if not expenses:
        return ""
    priced = []
    for x in expenses:
        raw = str(x.get("amount") or "").strip()
        if not raw:
            continue
        try:
            priced.append(Decimal(raw))
        except InvalidOperation:
            continue
    if not priced:
        return ""
    total = sum(priced, Decimal("0.00"))
    return f"{total:.2f}"

def expenses_shop_summary(expenses):
    if not expenses:
        return ""
    seen = set()
    parts = []
    for item in expenses:
        s = str(item.get("shop") or "").strip()
        if not s:
            continue
        key = s.casefold()
        if key in seen:
            continue
        seen.add(key)
        parts.append(s)
    return " · ".join(parts)[:1000]

def format_expenses_summary(expenses):
    if not expenses:
        return ""
    parts = []
    for item in expenses:
        etype = item.get("type") or "Other"
        shop = str(item.get("shop") or "").strip()
        raw_amt = str(item.get("amount") or "").strip()
        amt_txt = ""
        if raw_amt:
            try:
                amt = Decimal(raw_amt)
                amt_txt = f"${amt:,.2f}"
            except InvalidOperation:
                amt_txt = f"${raw_amt}"
        label = f"{etype} ({shop[:60]})" if shop else etype
        parts.append(f"{label} {amt_txt}".strip())
    return " + ".join(parts)

def amount_cents(value):
    if value is None or isinstance(value,bool): return None
    text=str(value).strip()
    # Legacy cases may store the dollar sign after the number. Do not guess ranges or other currencies.
    if not re.fullmatch(r"(?:USD\s*)?\$?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?\s*\$?\s*(?:USD)?",text,re.I) or text.count("$") > 1:return None
    try:
        n=Decimal(re.sub(r"USD|\$|,|\s","",text,flags=re.I))
        return int(n*100) if 0<=n<=10000000 else None
    except InvalidOperation:return None

def resolve_case_expense(case):
    """Resolve current fields only. Historical candidates never become live costs."""
    def raw(value):
        return "" if value is None else str(value).strip()
    amount = raw(case.get("amount"))
    alias = raw(case.get("repair_amount"))
    legacy_raw = amount or alias
    legacy_source = "amount" if amount else ("repair_amount" if alias else None)
    legacy_cents = amount_cents(legacy_raw)
    items, invalid, populated = [], 0, 0
    rows = case.get("expenses")
    for entry in rows if isinstance(rows, list) else []:
        if not isinstance(entry, dict):
            continue
        value = raw(entry.get("amount"))
        if not value:
            continue
        populated += 1
        cents = amount_cents(entry.get("amount"))
        if cents is None:
            invalid += 1
        elif cents > 0:
            items.append({"type": normalize_expense_type(entry.get("type"), preserve_unknown=True) or "Other",
                          "shop": raw(entry.get("shop")), "cents": cents})
    item_total = sum(item["cents"] for item in items)
    source = "expenses" if item_total > 0 else legacy_source
    total = item_total or (legacy_cents if legacy_cents and legacy_cents > 0 else None)
    conflicts = []
    if amount and alias and amount_cents(amount) != amount_cents(alias):
        conflicts.append("legacy_fields_disagree")
    if populated and legacy_raw and (invalid or item_total != legacy_cents):
        conflicts.append("breakdown_and_legacy_disagree")
    if invalid or (legacy_raw and legacy_cents is None):
        status = "unverified"
    elif conflicts:
        status = "conflict"
    elif total is not None:
        status = "priced"
    elif populated or legacy_raw:
        status = "zero"
    else:
        status = "missing"
    return {"source": source, "legacy_source": legacy_source, "legacy_raw": legacy_raw,
            "total_cents": total, "items": items, "status": status,
            "unverified_items": invalid, "conflicts": conflicts}


def case_expense_items(case):
    """Return total and items without double-counting the legacy aggregate."""
    resolved = resolve_case_expense(case)
    return resolved["total_cents"], resolved["items"]


def case_total_cents(case):
    cents, _ = case_expense_items(case)
    return cents if cents and cents > 0 else 0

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

# A truck that is stuck or was towed. "Brakes stuck" and similar mechanical wording must not match.
_TOW_ISSUE_RE = re.compile(
    r"^\W*(?:truck|trailer|unit)?\s*(?:is\s+)?(?:got\s+)?stuck(?:ed)?\W*$"
    r"|\bstuck(?:ed)?\s+(?:in|on)\s+(?:the\s+|a\s+)?(?:mud|snow|ice|ditch|grass|sand|dirt|road)\b"
    r"|\bblocked\s+in\s+(?:the\s+)?snow\b"
    r"|\bslipped\s+off\b|\bin\s+(?:the\s+|a\s+)ditch\b|\bwinch(?:ed)?\s+out\b"
    r"|\bneeds?\s+(?:a\s+)?tow(?:ing)?\b|^\W*tow(?:ed|ing)?\W*$", re.I)

def expense_category(case, items, resolver=None):
    """Category for this report only: tows are not brake or tire repairs.

    A category that a person picked always stays. The case itself never changes.
    """
    name, source = case_category(case, resolver)
    if source == "manual":
        return name, source
    towing = sum(x["cents"] for x in items if x["type"] == "Towing")
    if towing * 2 > sum(x["cents"] for x in items) or _TOW_ISSUE_RE.search(str(case.get("issue_text") or case.get("description") or "")):
        return "Towing", "inferred"
    return name, source

_ESTIMATE_RE = re.compile(r"(?<![a-z])(?:estimate|quote|quotation)(?![a-z])", re.I)
_NO_SHOP = {"", "unknown", "none", "n/a", "na", "-", "—"}

def recording_since(cases, local_date):
    """First case date with a cost. Earlier periods hold no costs to compare with."""
    days = []
    for c in cases:
        if expense_test_case(c) or str(c.get("status") or "").lower() == "missed" or case_total_cents(c) <= 0:
            continue
        try:
            days.append(date.fromisoformat(local_date(c)).isoformat())
        except (ValueError, TypeError):
            continue
    return min(days, default=None)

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
    rows=[]; seen=set(); undated=0; cases_total=0; unpriced=[]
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
        wanted=str((filters or {}).get("type") or "").casefold()
        counted=not wanted or str(c.get("vehicle_type") or "Unknown").casefold()==wanted
        cases_total+=counted
        cents,items=case_expense_items(c)
        if cents is None or cents<=0:
            shop=str(c.get("shop_info") or "").strip()
            if counted and str(c.get("status") or "").lower()=="done" and shop.casefold() not in _NO_SHOP and resolve_case_expense(c)["status"]=="missing":
                unpriced.append({"id":cid,"date":day,"unit":str(c.get("unit_number") or "Unknown"),"shop":shop[:120],"cents":None,"reasons":["no_amount"]})
            continue
        issue=str(c.get("issue_text") or c.get("description") or "")
        category_name,category_source=expense_category(c,items,category_resolver)
        invoices=[]
        for a in c.get("workspace_attachments") or []:
            if not isinstance(a,dict) or not a.get("id") or a.get("category")!="proof" or a.get("proof_type") not in ("invoice","receipt"):continue
            invoices.append({"name":str(a.get("name") or "Invoice"),"url":"/api/workspace/cases/"+quote(cid,safe="")+"/attachments/"+quote(str(a["id"]),safe="")})
        rows.append({"id":cid,"date":day,"unit":str(c.get("unit_number") or "Unknown"),"type":str(c.get("vehicle_type") or "Unknown").title(),"shop":str(c.get("shop_info") or "Unknown"),"issue":issue[:240],"category":category_name,"category_source":category_source,"cents":cents,"expenses":items,"invoices":invoices})
    rows.sort(key=lambda x:x["date"],reverse=True)
    filters = filters or {}
    options = {k: sorted({str(x[k]) for x in rows}, key=str.casefold) for k in ("type", "category")}
    shop_opts = set()
    for x in rows:
        item_shops = [it["shop"] for it in x["expenses"] if it.get("shop")]
        if item_shops:
            shop_opts.update(item_shops)
        else:
            shop_opts.add(str(x["shop"]))
    options["shop"] = sorted(shop_opts, key=str.casefold)
    options["expense_type"] = sorted(
        {item["type"] for x in rows for item in x["expenses"]} | ({"Unitemized"} if any(not x["expenses"] for x in rows) else set()),
        key=lambda v: (v == "Unitemized", v.casefold()),
    )
    def matches(row):
        for key in ("type", "category"):
            if filters.get(key) and str(row[key]).casefold() != str(filters[key]).casefold():
                return False
        if filters.get("shop"):
            want_shop = str(filters["shop"]).casefold()
            if str(row["shop"]).casefold() != want_shop and not any(str(it.get("shop") or "").casefold() == want_shop for it in row["expenses"]):
                return False
        if filters.get("expense_type"):
            want_et = str(filters["expense_type"]).casefold()
            if want_et == "unitemized":
                if row["expenses"]: return False
            elif not any(item["type"].casefold() == want_et for item in row["expenses"]):
                return False
        if filters.get("search"):
            needle = str(filters["search"]).casefold()
            et_text = " ".join(f"{item['type']} {item.get('shop', '')}" for item in row["expenses"])
            if needle not in (" ".join(str(row.get(k, "")) for k in ("unit", "issue", "shop", "category", "type")) + " " + et_text).casefold():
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
    review=[]
    for x in priced:
        reasons=[]
        if not x["invoices"]:reasons.append("no_receipt")
        elif all(_ESTIMATE_RE.search(i["name"]) for i in x["invoices"]):reasons.append("estimate")
        if x["shop"].strip().casefold() in _NO_SHOP and not any(i.get("shop") for i in x["expenses"]):reasons.append("no_shop")
        if reasons:review.append({"id":x["id"],"date":x["date"],"unit":x["unit"],"shop":x["shop"][:120],"cents":x["cents"],"reasons":reasons})
    review.sort(key=lambda x:-x["cents"])
    if not set(filters)-{"type"}:review+=sorted(unpriced,key=lambda x:x["date"],reverse=True)
    total=sum(x["cents"] for x in priced)
    def group(key):
        result=defaultdict(lambda:{"count":0,"cents":0,"priced":0})
        for x in rows:
            v=result[x[key]];v["count"]+=1
            if x["cents"] is not None:v["cents"]+=x["cents"];v["priced"]+=1
        return sorted([dict(v,label=k) for k,v in result.items()],key=lambda x:(-x["cents"],-x["count"]))
    shop_agg=defaultdict(lambda:{"count":0,"cents":0,"priced":0})
    for x in priced:
        if x["expenses"]:
            seen_shops=set()
            for item in x["expenses"]:
                sname=item.get("shop") or x["shop"] or "Unknown"
                b=shop_agg[sname]
                b["cents"]+=item["cents"]
                if sname not in seen_shops:
                    b["count"]+=1; b["priced"]+=1; seen_shops.add(sname)
        else:
            b=shop_agg[x["shop"]]
            b["count"]+=1; b["priced"]+=1; b["cents"]+=x["cents"]
    shops=sorted([dict(v,label=k) for k,v in shop_agg.items()],key=lambda x:(-x["cents"],-x["count"]))
    et_agg=defaultdict(lambda:{"cents":0,"count":0,"cases":0,"unitemized":False})
    itemized_cases=0; unitemized_cases=0; itemized_cents=0; unitemized_cents=0
    for x in priced:
        if x["expenses"]:
            itemized_cases+=1
            seen_types=set()
            for item in x["expenses"]:
                b=et_agg[item["type"]]
                b["cents"]+=item["cents"]; b["count"]+=1
                itemized_cents+=item["cents"]
                if item["type"] not in seen_types:
                    b["cases"]+=1; seen_types.add(item["type"])
        else:
            unitemized_cases+=1
            unitemized_cents+=x["cents"]
            b=et_agg["Unitemized"]
            b["cents"]+=x["cents"]; b["count"]+=1; b["cases"]+=1; b["unitemized"]=True
    expense_types=sorted(
        [dict(v,label=k) for k,v in et_agg.items()],
        key=lambda x:(x["unitemized"],-x["cents"],-x["count"],x["label"]),
    )
    trend=defaultdict(int)
    monthly=not start or (date.fromisoformat(end)-date.fromisoformat(start)).days>90
    for x in priced:trend[x["date"][:7] if monthly else x["date"]]+=x["cents"]
    repeated=defaultdict(lambda:{"count":0,"cents":0})
    for x in rows:
        if x["unit"]=="Unknown" or x["category_source"]=="missing":continue
        v=repeated[(x["type"],x["unit"],x["category"])];v["count"]+=1;v["cents"]+=x["cents"] or 0
    repeats=sorted([dict(v,label=" · ".join(k)) for k,v in repeated.items() if v["count"]>1],key=lambda x:(-x["count"],-x["cents"]))
    return {"cases_total":cases_total,"review":review,"rows":rows,"filter_options":options,"category_coverage":{"missing":sum(x["category_source"]=="missing" for x in rows),"categorized":sum(x["category_source"]!="missing" for x in rows)},"expense_type_coverage":{"itemized_cases":itemized_cases,"unitemized_cases":unitemized_cases,"itemized_cents":itemized_cents,"unitemized_cents":unitemized_cents},"signals":expense_signals(priced),"total_cents":total,"priced":len(priced),"missing_amount":len(rows)-len(priced),"missing_invoice":sum(not x["invoices"] for x in priced if x["cents"]>0),"average_cents":round(total/len(priced)) if priced else None,"highest_cents":max((x["cents"] for x in priced),default=None),"undated":undated,"types":group("type"),"categories":group("category"),"expense_types":expense_types,"units":group("unit"),"shops":shops,"repeats":repeats,"trend":[{"label":k,"cents":v} for k,v in sorted(trend.items())]}

def report(cases,local_date,start,end,category_resolver=None,filters=None):
    current=summarize(cases,local_date,start,end,category_resolver,filters)
    current["period"]={"start":start,"end":end}
    current["filters"]=filters or {}
    # Every equipment type stays on the page while one of them is selected.
    current["types_all"]=summarize(cases,local_date,start,end,category_resolver,{k:v for k,v in filters.items() if k!="type"})["types"] if (filters or {}).get("type") else current["types"]
    current["previous"]=None
    current["recording_since"]=since=recording_since(cases,local_date)
    if start:
        first=date.fromisoformat(start); last=date.fromisoformat(end)
        duration=(last-first).days+1
        prev_end=first-timedelta(days=1)
        prev_start=first-timedelta(days=duration)
        previous=summarize(cases,local_date,prev_start.isoformat(),prev_end.isoformat(),category_resolver,filters)
        current["previous"]={k:previous[k] for k in ("total_cents","priced","average_cents","highest_cents")}
        current["previous"]["start"]=prev_start.isoformat()
        current["previous"]["end"]=prev_end.isoformat()
        # Costs that nobody recorded are not zero spending, so such a period proves no growth.
        current["previous"]["comparable"]=bool(since and prev_start.isoformat()>=since)
    # Explicit zero buckets distinguish no repair costs from missing chart labels.
    if start and (date.fromisoformat(end)-date.fromisoformat(start)).days<=90:
        values={x["label"]:x["cents"] for x in current["trend"]}
        first=date.fromisoformat(start); last=date.fromisoformat(end)
        current["trend"]=[{"label":(first+timedelta(days=i)).isoformat(),"cents":values.get((first+timedelta(days=i)).isoformat(),0)} for i in range((last-first).days+1)]
    return current


def highlight_facts(x):
    """Plain facts for the page's AI Highlights. Every number in the text must come from here."""
    def usd(cents): return f"${cents / 100:,.2f}"
    total = x["total_cents"]
    if not x["priced"] or not total:
        return []
    def share(cents): return f"{round(cents / total * 100)}%"
    facts = [f"{x['priced']} repairs with a recorded cost, {usd(total)} in total, {usd(x['average_cents'])} on average."]
    before = x.get("previous") or {}
    if before.get("comparable") and before.get("total_cents"):
        change = round((total - before["total_cents"]) / before["total_cents"] * 100)
        facts.append(f"The period before had {usd(before['total_cents'])}, so spending is {'up' if change > 0 else 'down'} {abs(change)}%." if change else "Spending is the same as in the period before.")
    for c in [c for c in x["categories"] if c["label"] != "No issue category"][:2]:
        facts.append(f"{c['label']}: {c['count']} repairs, {usd(c['cents'])}, {share(c['cents'])} of the money.")
    if x["priced"] >= 10:
        facts.append(f"The 5 most expensive repairs make up {share(sum(sorted((r['cents'] for r in x['rows']), reverse=True)[:5]))} of the money.")
    if x["units"] and x["units"][0]["label"] != "Unknown":
        u = x["units"][0]
        facts.append(f"Unit {u['label']} cost the most: {usd(u['cents'])} in {u['count']} repairs.")
    if x["repeats"]:
        kind, unit, *what = x["repeats"][0]["label"].split(" · ")
        facts.append(f"{kind} {unit} had the same kind of repair ({' · '.join(what)}) {x['repeats'][0]['count']} times.")
    bare = [r for r in x["rows"] if not r["invoices"]]
    if bare:
        facts.append(f"{len(bare)} repairs have no receipt, {usd(sum(r['cents'] for r in bare))} together.")
    return facts

def _numbers(text):
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}

def checked_highlight(text, facts):
    """Return the AI text only when it is short, plain and uses no number that is not in the facts."""
    text = re.sub(r"\s+", " ", str(text or "")).strip().strip('"')
    if not 20 <= len(text) <= 420 or re.search(r"[*#`\[\]{}<>]", text) or not _numbers(text) <= _numbers(" ".join(facts)):
        return ""
    return text
