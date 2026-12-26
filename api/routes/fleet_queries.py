"""Fleet, unit history and financial read endpoints."""
from collections import Counter
from datetime import datetime
import re
from flask import jsonify, request, session
from backend.storage import db as kurtex_db

from backend.storage.unit_tags import equipment_map, has_unit, unit_tags


def register(app, logger, DataUnavailable, DATA_DIR, _current_allowed_pages, chicago_now, load_cases, case_local_date, _resolve_case_category, serialize_case, fmt_dt, ai_text=None, agent_name=None, case_media=None):
    @app.route("/api/fleet_expenses")
    def api_fleet_expenses():
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if "kurtex_intelligence" not in _current_allowed_pages() or "cases" not in _current_allowed_pages():return jsonify(error="forbidden"),403
        from backend.ai.fleet_expenses import report
        today=chicago_now().date()
        try:
            start=request.args.get("start") or ""
            end=request.args.get("end") or today.isoformat()
            if start: datetime.strptime(start,"%Y-%m-%d")
            datetime.strptime(end,"%Y-%m-%d")
            if start and start>end:raise ValueError()
        except ValueError:return jsonify(error="Invalid date range"),400
        # Expense inclusion is decided once by report(), using the developer test flag only.
        cases=[c for c in load_cases() if isinstance(c,dict)]
        filters = {}
        for key in ("type", "category", "shop", "search", "expense_type"):
            value = request.args.get(key, "").strip()[:240]
            if value: filters[key] = value
        invoice = request.args.get("invoice", "").strip()
        if invoice:
            if invoice not in ("with", "without"): return jsonify(error="Invalid invoice filter"), 400
            filters["invoice"] = invoice
        for key in ("min_cents", "max_cents"):
            value = request.args.get(key, "").strip()
            if value:
                try:
                    cents = int(value)
                    if cents < 0 or cents > 1000000000: raise ValueError()
                except ValueError: return jsonify(error="Invalid amount filter"), 400
                filters[key] = cents
        if filters.get("min_cents", 0) > filters.get("max_cents", 1000000000):
            return jsonify(error="Minimum amount exceeds maximum"), 400
        return jsonify(report(cases,case_local_date,start,end,_resolve_case_category,filters))

    highlights = {}

    @app.route("/api/fleet_expenses/highlights")
    def api_fleet_expense_highlights():
        if not session.get("user"):return jsonify(error="unauthorized"),401
        if "kurtex_intelligence" not in _current_allowed_pages() or "cases" not in _current_allowed_pages():return jsonify(error="forbidden"),403
        from backend.ai.fleet_expenses import checked_highlight, highlight_facts, report
        try:
            start=request.args.get("start") or ""
            end=request.args.get("end") or chicago_now().date().isoformat()
            if start: datetime.strptime(start,"%Y-%m-%d")
            datetime.strptime(end,"%Y-%m-%d")
            if start and start>end:raise ValueError()
        except ValueError:return jsonify(error="Invalid date range"),400
        kind=request.args.get("type","").strip()[:40]
        facts=highlight_facts(report([c for c in load_cases() if isinstance(c,dict)],case_local_date,start,end,_resolve_case_category,{"type":kind} if kind else {}))
        if not facts or not ai_text:return jsonify(text="")
        # The same facts give the same text, so the AI is asked again only when a number changes.
        key="\n".join(facts)
        if key not in highlights:
            try:
                raw=ai_text([{"role":"system","content":"You write for a truck fleet manager. Use only the given facts and copy every number exactly. Never calculate, guess causes or invent anything."},
                             {"role":"user","content":"Write 2 or 3 short plain sentences in English that tell the manager where to look first: what takes the biggest share, which unit or repeat repair stands out, and missing receipts. The page already shows the total, the number of repairs and the average, so do not repeat them. No greeting, no lists, no markdown. Facts:\n- "+"\n- ".join(facts)}],max_tokens=170,temperature=0.2)
            except Exception as e:
                logger.info("Fleet expense highlights fallback: %s",e)
                return jsonify(text="")
            if len(highlights)>200:highlights.clear()
            highlights[key]=checked_highlight(raw,facts)
        return jsonify(text=highlights[key])

    @app.route("/api/unit")
    def api_unit():
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        unit_number = request.args.get("unit","").strip()
        vtype = request.args.get("vtype","").strip().lower()
        if not unit_number: return jsonify({"error":"no unit"}), 400
        try:
            all_cases = load_cases()
            unit_cases = [c for c in all_cases if has_unit(c.get("unit_number"), unit_number)]
            def unit_type(c):
                return equipment_map(c).get(unit_number.lstrip("#").strip().upper(), "")
            if vtype:
                unit_cases = [c for c in unit_cases if unit_type(c) in ("", vtype)]
            unit_cases.sort(key=lambda c: c.get("opened_at",""), reverse=True)
            total  = len(unit_cases)
            active = sum(1 for c in unit_cases if c.get("status") in ("open","assigned","reported","missed"))
            done   = sum(1 for c in unit_cases if c.get("status") == "done")
            missed = sum(1 for c in unit_cases if c.get("status") == "missed")
            issue_counts = Counter((c.get("issue_text","").strip() or "")[:60] for c in unit_cases if c.get("issue_text","").strip())
            return jsonify({
                "unit": unit_number,
                "vtype": (unit_type(unit_cases[0]) if unit_cases else ""),
                "total": total, "active": active, "done": done, "missed": missed,
                "top_issues": [{"issue": iss, "count": cnt} for iss, cnt in issue_counts.most_common(5)],
                "cases": [serialize_case(c) for c in unit_cases[:50]],
            })
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_unit error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500


    studio_cache = {"version": None, "units": {}}

    @app.route("/api/unit/studio")
    def api_unit_studio():
        """Unit Studio: cases, costs, invoices, files, shops and drivers of one unit."""
        if not session.get("user"): return jsonify({"error":"unauthorized"}), 401
        pages = _current_allowed_pages()
        if "cases" not in pages: return jsonify(error="forbidden"), 403
        unit = request.args.get("unit","").strip()[:60]
        kind = request.args.get("vtype","").strip().lower()
        if not unit.lstrip("#").strip(): return jsonify({"error":"no unit"}), 400
        if kind not in ("truck", "trailer", "reefer"): kind = ""
        from backend.ai.unit_studio import build
        # Costs are for people who may open Fleet Expenses.
        money, today = "kurtex_intelligence" in pages, chicago_now().date()
        try:
            version = (str(DATA_DIR), kurtex_db.get_version("cases_version", DATA_DIR), today.isoformat())
            key = (unit.upper(), kind, money)
            if studio_cache["version"] == version and key in studio_cache["units"]:
                return jsonify(studio_cache["units"][key])
            data = build(load_cases(), unit, kind, local_date=case_local_date, today=today, resolver=_resolve_case_category,
                         person=agent_name or (lambda c: c.get("agent_name")), when=fmt_dt, media=case_media or (lambda c: []), money=money)
            if studio_cache["version"] != version or len(studio_cache["units"]) > 60:
                studio_cache.update(version=version, units={})
            studio_cache["units"][key] = data
            return jsonify(data)
        except DataUnavailable:
            raise
        except Exception:
            logger.exception("Unit Studio failed")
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
                if vtype and vtype not in equipment_map(c).values(): continue
                values = [c.get(k, "") for k in searchable_fields]
                # Include simple/list/dict values so case history and imported metadata are searchable too.
                values.extend(v for k,v in c.items() if k not in searchable_fields and isinstance(v,(str,int,float)))
                haystacks = [norm(v) for v in values]
                tags = unit_tags(c.get("unit_number"))
                hits = [t for t in tags if needle in norm(t) or
                        (needle.isdigit() and needle == re.sub(r"[^0-9]+", "", norm(t)))]
                if hits or any(needle in h for h in haystacks):
                    matches.append((c, hits or tags))
            from collections import defaultdict
            by_unit = defaultdict(lambda: {"cases": [], "vtype": ""})
            for c, tags in matches:
                types = equipment_map(c)
                for unit in tags:
                    ctype = types.get(unit, "")
                    if vtype and ctype != vtype:
                        continue
                    by_unit[(unit, ctype)]["vtype"] = ctype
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
            cache_key = ("v3", str(DATA_DIR), kurtex_db.get_version("cases_version", DATA_DIR))
            if _FLEET_CACHE["key"] == cache_key and _FLEET_CACHE["payload"] is not None:
                return jsonify(_FLEET_CACHE["payload"])
            from backend.ai.fleet_expenses import case_total_cents, expense_test_case
            # Test cases are not fleet reports, and their made-up amounts are not spending.
            cases = [c for c in load_cases() if c.get("vehicle_type") and not expense_test_case(c)]
            total         = len(cases)
            truck_count   = sum(1 for c in cases if c.get("vehicle_type") == "truck")
            trailer_count = sum(1 for c in cases if c.get("vehicle_type") == "trailer")
            reefer_count  = sum(1 for c in cases if c.get("vehicle_type") == "reefer")
            unit_counts = Counter(pair for c in cases for pair in equipment_map(c).items())
            truck_breakdowns = Counter({unit: count for (unit, kind), count in unit_counts.items() if kind == "truck"})
            load_counts   = Counter(c.get("load_type","").strip() for c in cases if c.get("load_type","").strip())

            active_statuses = {"open", "assigned", "reported", "missed"}
            placeholder_re = re.compile(r"^(?:-|—|–|n/?a|none|unknown|not set|unassigned)$", re.I)

            def _clean_issue_label(raw):
                txt = re.sub(r"(?:^|\s)#repairs\b[\s:,-]*", " ", str(raw or ""), flags=re.I)
                txt = re.sub(r"\s+", " ", txt).strip()
                txt = re.sub(r"^(?:issue|problem|complaint|driver reports?|reported issue)\s*[:\-]\s*", "", txt, flags=re.I).strip()
                return txt

            def _case_cost_cents(c):
                return case_total_cents(c)

            driver_buckets = {}
            issue_buckets = {}
            total_fleet_cost_cents = 0
            priced_case_count = 0

            for c in sorted(cases, key=lambda x: x.get("opened_at","")):
                st = (c.get("status") or "open").strip().lower()
                is_act = st in active_statuses
                vtype = (c.get("vehicle_type") or "").strip().lower()
                opened_at = c.get("opened_at") or ""
                cost_cents = _case_cost_cents(c)
                if cost_cents > 0:
                    total_fleet_cost_cents += cost_cents
                    priced_case_count += 1
                shop = (c.get("shop_info") or c.get("shop_name") or "").strip()
                if shop and placeholder_re.match(shop):
                    shop = ""
                clean_iss = _clean_issue_label(c.get("issue_text") or c.get("description") or "")

                drv = (c.get("report_driver") or c.get("driver_name") or "").strip()
                if drv and not placeholder_re.match(drv):
                    dkey = drv.casefold()
                    db = driver_buckets.get(dkey)
                    if not db:
                        db = {
                            "name": drv,
                            "count": 0,
                            "active_count": 0,
                            "resolved_count": 0,
                            "units": Counter(),
                            "vtypes": Counter(),
                            "issues": Counter(),
                            "shops": Counter(),
                            "latest_at": "",
                            "latest_issue": "",
                            "last_case_id": "",
                            "total_cost_cents": 0,
                        }
                        driver_buckets[dkey] = db
                    db["count"] += 1
                    if is_act:
                        db["active_count"] += 1
                    else:
                        db["resolved_count"] += 1
                    for unit, unit_kind in equipment_map(c).items():
                        db["units"][(unit, unit_kind)] += 1
                    if vtype:
                        db["vtypes"][vtype] += 1
                    if clean_iss:
                        db["issues"][clean_iss[:110]] += 1
                    if shop:
                        db["shops"][shop[:60]] += 1
                    db["total_cost_cents"] += cost_cents
                    if opened_at >= db["latest_at"]:
                        db["latest_at"] = opened_at
                        db["latest_issue"] = clean_iss[:140] or db["latest_issue"]
                        db["last_case_id"] = c.get("id", "") or db["last_case_id"]

                if clean_iss and not placeholder_re.match(clean_iss):
                    ikey = re.sub(r"[^a-z0-9]+", " ", clean_iss.lower()).strip()[:64]
                    if ikey:
                        ib = issue_buckets.get(ikey)
                        if not ib:
                            cat_name = ""
                            try:
                                cat_name, _ = _resolve_case_category(c)
                            except Exception:
                                cat_name = ""
                            ib = {
                                "label": clean_iss[:140],
                                "count": 0,
                                "active_count": 0,
                                "resolved_count": 0,
                                "units": Counter(),
                                "vtypes": Counter(),
                                "drivers": Counter(),
                                "latest_at": "",
                                "total_cost_cents": 0,
                                "category": str(cat_name or "").strip(),
                            }
                            issue_buckets[ikey] = ib
                        ib["count"] += 1
                        if is_act:
                            ib["active_count"] += 1
                        else:
                            ib["resolved_count"] += 1
                        for unit, unit_kind in equipment_map(c).items():
                            ib["units"][(unit, unit_kind)] += 1
                        if vtype:
                            ib["vtypes"][vtype] += 1
                        if drv and not placeholder_re.match(drv):
                            ib["drivers"][drv] += 1
                        ib["total_cost_cents"] += cost_cents
                        if opened_at >= ib["latest_at"]:
                            ib["latest_at"] = opened_at
                        if len(clean_iss) < len(ib["label"]) and len(clean_iss) >= 8:
                            ib["label"] = clean_iss[:140]

            top_drivers = []
            for db in sorted(driver_buckets.values(), key=lambda x: (-x["count"], -x["active_count"], x["name"].lower()))[:15]:
                primary_vt = db["vtypes"].most_common(1)[0][0] if db["vtypes"] else ""
                top_iss = db["issues"].most_common(1)[0][0] if db["issues"] else db["latest_issue"]
                top_drivers.append({
                    "unit": db["name"],
                    "driver": db["name"],
                    "vtype": primary_vt,
                    "count": db["count"],
                    "active_count": db["active_count"],
                    "resolved_count": db["resolved_count"],
                    "unit_count": len(db["units"]),
                    "units": [{"unit": u, "vtype": vt, "count": cnt} for (u, vt), cnt in db["units"].most_common(4)],
                    "top_issue": top_iss,
                    "latest_issue": db["latest_issue"] or top_iss,
                    "latest_date": fmt_dt(db["latest_at"]) if db["latest_at"] else "",
                    "last_case_id": db["last_case_id"],
                    "total_cost_cents": db["total_cost_cents"],
                    "shops": [sh for sh, _ in db["shops"].most_common(2)],
                })

            top_issues = []
            for ib in sorted(issue_buckets.values(), key=lambda x: (-x["count"], -x["active_count"], x["label"].lower()))[:12]:
                primary_vt = ib["vtypes"].most_common(1)[0][0] if ib["vtypes"] else ""
                share_pct = round((ib["count"] / total) * 100, 1) if total else 0
                top_issues.append({
                    "unit": ib["label"],
                    "issue": ib["label"],
                    "vtype": primary_vt,
                    "count": ib["count"],
                    "share_pct": share_pct,
                    "active_count": ib["active_count"],
                    "resolved_count": ib["resolved_count"],
                    "unit_count": len(ib["units"]),
                    "sample_units": [{"unit": u, "vtype": vt, "count": cnt} for (u, vt), cnt in ib["units"].most_common(4)],
                    "vtypes": dict(ib["vtypes"]),
                    "driver_count": len(ib["drivers"]),
                    "latest_date": fmt_dt(ib["latest_at"]) if ib["latest_at"] else "",
                    "total_cost_cents": ib["total_cost_cents"],
                    "category": ib["category"],
                })

            latest_by_unit = {}
            active_by_unit = {}
            for c in sorted(cases, key=lambda x: x.get("opened_at","")):
                for unit, vtype in equipment_map(c).items():
                    latest_by_unit[(unit, vtype)] = c
                    if c["status"] in ("open","assigned","reported","missed"): active_by_unit[(unit,vtype)] = c
            fleet_status = []
            for (unit, vtype), c in latest_by_unit.items():
                c = active_by_unit.get((unit,vtype), c)
                status = c.get("status") or "open"
                fleet_status.append({
                    "unit": unit,
                    "vtype": vtype,
                    "case_id": c.get("id",""),
                    "status": "active" if status in active_statuses else "repaired",
                    "case_status": status,
                    "report_count": int(unit_counts.get((unit, vtype), 1)),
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
                "total_reports": total, "unique_units": len(fleet_status),
                "truck_count": truck_count,
                "trailer_count": trailer_count, "reefer_count": reefer_count,
                "active_units": active_units,
                "repaired_units": repaired_units,
                "top_units":    [{"unit":u,"vtype":vt,"count":cnt} for (u,vt),cnt in unit_counts.most_common(10)],
                "top_broken_trucks": [{"unit":u,"vtype":"truck","count":cnt} for u,cnt in truck_breakdowns.most_common(10)],
                "top_drivers":  top_drivers,
                "top_issues":   top_issues,
                "insights_summary": {
                    "unique_drivers": len(driver_buckets),
                    "active_driver_cases": sum(db["active_count"] for db in driver_buckets.values()),
                    "unique_issues": len(issue_buckets),
                    "priced_cases": priced_case_count,
                    "total_cost_cents": total_fleet_cost_cents,
                },
                "load_types":   [{"unit":lt,"vtype":"","count":cnt} for lt,cnt in load_counts.most_common(6)],
                "fleet_status": fleet_status,
            }
            _FLEET_CACHE.update({"key":cache_key,"payload":payload})
            return jsonify(payload)
        except DataUnavailable:
            raise
        except Exception as e:
            logger.error(f"api_fleet error: {e}")
            return jsonify({"error": "Unable to load data. Please retry."}), 500



    return api_fleet_expenses, api_unit, api_issue_search, api_fleet
