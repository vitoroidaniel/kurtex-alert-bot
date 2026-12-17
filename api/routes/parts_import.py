"""Parts Manual import routes; explicit dependencies preserve the server contract."""
import json
import os
import re
import time
import urllib.request
from flask import Response, jsonify, request, session


def register(app, logger, _current_viewer_role, _parts_manual_ai_call, ai_configured, load_cases, is_history_test_case, is_test_group_name, *, catalog=None, jobs=None, smart_lists=None, fleet_sheets=None, visuals=None):
    native = catalog is not None
    dependencies=(catalog,jobs,smart_lists,fleet_sheets,visuals)
    if any(x is not None for x in dependencies) and any(x is None for x in dependencies):
        raise ValueError("All Parts Manual import repositories must be supplied together")
    if not native:
        from backend.storage import parts_manual_store as catalog, parts_import_jobs as jobs
        from backend.storage import smart_lists_store as smart_lists, fleet_sheets_store as fleet_sheets
        from backend.storage import parts_visual_store as visuals
    from backend.core.parts_manual_rules import normalize_part_number
    pm_store=store=catalog
    sl_store=smart_lists
    present=visuals.present
    def _extract_import_part_codes(raw) -> list[str]:
        """Extract clean part-number tokens from a cell/field value, rejecting dates, prices, URLs, and plain prose."""
        if not raw:
            return []
        if isinstance(raw, list):
            chunks = [str(x or "") for x in raw]
        else:
            chunks = re.split(r"[\r\n,;]+", str(raw))

        out: list[str] = []
        seen: set[str] = set()
        for chunk in chunks:
            s = re.sub(r"https?://\S+", "", chunk).strip()
            if not s:
                continue
            # If the cell itself looks like a single clean part number (e.g. "2180879PE", "SA-K043197", "W01-358-9781")
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._\-/ ]{2,34}", s) and re.search(r"\d", s):
                cand = re.sub(r"\s+", " ", s).strip()
                if not re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\$?\d+(?:\.\d{1,2})?", cand):
                    # Reject pure 4-digit years/unit numbers if there are no letters and length <= 4
                    if re.search(r"[A-Za-z]", cand) or len(re.sub(r"[^0-9]", "", cand)) >= 5:
                        key = re.sub(r"[^a-z0-9]+", "", cand.lower())
                        if len(key) >= 4 and key not in seen:
                            seen.add(key)
                            out.append(cand[:60])
                            continue
            # Otherwise look for explicit alphanumeric part-number tokens inside descriptive cells (e.g. "Thermostat 2180879PE")
            for tok in re.findall(r"\b[A-Za-z0-9][A-Za-z0-9\-_/]{3,28}\b", s):
                if not (re.search(r"[A-Za-z]", tok) and re.search(r"\d", tok)):
                    continue
                if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d+(?:in|mm|cm|ft|lb|lbs|psi|amp|amps|v|kv|hp|rpm|mph|gal|qt|oz)", tok, re.I):
                    continue
                key = re.sub(r"[^a-z0-9]+", "", tok.lower())
                if len(key) >= 4 and key not in seen:
                    seen.add(key)
                    out.append(tok[:60])
        return out


    def _discover_part_import_sources() -> list[dict]:
        """Scan Smart Lists, Fleet Sheets, and Cases for part-number lists, deduplicated against Parts Manual."""


        existing_parts = pm_store.list_parts()
        existing_norms: set[str] = set()
        for p in existing_parts:
            pn_n = normalize_part_number(p.get("part_number") or "")
            if pn_n:
                existing_norms.add(pn_n)
            for oem in (p.get("oem_numbers") or []):
                on = normalize_part_number(oem)
                if on:
                    existing_norms.add(on)

        pn_col_re = re.compile(r"\b(part\s*(number|no\.?|#|num|code|id)|p/?n|oem|sku|item\s*(#|no\.?|number))\b", re.I)
        loose_part_col_re = re.compile(r"\bpart\b", re.I)
        name_col_re = re.compile(r"\b(part\s*name|name|description|title|component|item)\b", re.I)
        mfg_col_re = re.compile(r"\b(manufacturer|brand|make|mfg|vendor)\b", re.I)
        eq_col_re = re.compile(r"\b(equipment|vehicle|type)\b", re.I)
        unit_col_re = re.compile(r"\b(unit|truck|trailer)\b", re.I)
        url_col_re = re.compile(r"\b(link|url|source|website)\b", re.I)
        note_col_re = re.compile(r"\b(note|comment|issue|detail|reason|context)\b", re.I)

        def _norm_eq(v: str) -> str:
            low = str(v or "").lower()
            if "reefer" in low:
                return "reefer"
            if "trailer" in low:
                return "trailer"
            if "truck" in low or "tractor" in low:
                return "truck"
            return ""

        def _finalize_source(src_id: str, kind: str, name: str, raw_items: list[dict]) -> dict | None:
            deduped: list[dict] = []
            seen_local: set[str] = set()
            for it in raw_items:
                pn = (it.get("part_number") or "").strip()
                norm = normalize_part_number(pn)
                if len(norm) < 4 or norm in seen_local:
                    continue
                seen_local.add(norm)
                deduped.append({
                    "part_number": pn[:60],
                    "name": str(it.get("name") or "").strip()[:140],
                    "manufacturer": str(it.get("manufacturer") or "").strip()[:80],
                    "equipment_type": _norm_eq(it.get("equipment_type") or ""),
                    "related_context": str(it.get("related_context") or "").strip()[:300],
                    "source_urls": str(it.get("source_urls") or "").strip()[:600],
                    "already_exists": norm in existing_norms,
                })
            if not deduped:
                return None
            new_cnt = sum(1 for x in deduped if not x["already_exists"])
            dup_cnt = len(deduped) - new_cnt
            return {
                "id": src_id,
                "kind": kind,
                "name": name[:90],
                "total_unique": len(deduped),
                "new_count": new_cnt,
                "duplicate_count": dup_cnt,
                "items": deduped,
            }

        sources: list[dict] = []

        # 1. Smart Lists
        try:

            for lst in sl_store.list_all():
                fields = lst.get("fields") or []
                lname = str(lst.get("name") or "")
                is_part_list = bool(re.search(r"\bparts?\b", lname, re.I))
                pn_keys = [f["key"] for f in fields if pn_col_re.search(f"{f.get('label','')} {f.get('key','')}")]
                if not pn_keys and is_part_list:
                    pn_keys = [f["key"] for f in fields if loose_part_col_re.search(f"{f.get('label','')} {f.get('key','')}")]
                if not pn_keys:
                    continue
                _, entries = sl_store.get_list_with_entries(lst["id"])
                if not entries:
                    continue
                name_keys = [f["key"] for f in fields if f["key"] not in pn_keys and name_col_re.search(f"{f.get('label','')} {f.get('key','')}")]
                mfg_keys = [f["key"] for f in fields if mfg_col_re.search(f"{f.get('label','')} {f.get('key','')}")]
                eq_keys = [f["key"] for f in fields if eq_col_re.search(f"{f.get('label','')} {f.get('key','')}")]
                unit_keys = [f["key"] for f in fields if unit_col_re.search(f"{f.get('label','')} {f.get('key','')}")]
                url_keys = [f["key"] for f in fields if url_col_re.search(f"{f.get('label','')} {f.get('key','')}")]
                note_keys = [f["key"] for f in fields if note_col_re.search(f"{f.get('label','')} {f.get('key','')}")]

                raw_items: list[dict] = []
                for ent in entries:
                    vals = ent.get("values") or {}
                    codes: list[str] = []
                    for k in pn_keys:
                        codes.extend(_extract_import_part_codes(vals.get(k)))
                    if not codes:
                        continue
                    ctx_bits = [str(vals.get(k) or "").strip() for k in (unit_keys + note_keys) if str(vals.get(k) or "").strip()]
                    url_bits = [str(vals.get(k) or "").strip() for k in url_keys if "http" in str(vals.get(k) or "")]
                    for code in codes:
                        raw_items.append({
                            "part_number": code,
                            "name": next((str(vals.get(k) or "").strip() for k in name_keys if str(vals.get(k) or "").strip()), ""),
                            "manufacturer": next((str(vals.get(k) or "").strip() for k in mfg_keys if str(vals.get(k) or "").strip()), ""),
                            "equipment_type": next((str(vals.get(k) or "").strip() for k in eq_keys if str(vals.get(k) or "").strip()), ""),
                            "related_context": " · ".join(ctx_bits[:3]),
                            "source_urls": "\n".join(url_bits[:2]),
                        })
                built = _finalize_source(f"smart_list:{lst['id']}", "smart_list", lname or "Smart List", raw_items)
                if built:
                    sources.append(built)
        except Exception as exc:
            logger.warning("Smart Lists import discovery skipped: %s", exc)

        # 2. Fleet Sheets
        try:
            for sh,rows in fleet_sheets.part_import_sources():
                sname = str(sh["name"] or "")
                try:
                    cols = json.loads(sh["columns_json"] or "[]")
                except Exception:
                    cols = []
                is_part_sheet = bool(re.search(r"\bparts?\b", sname, re.I))
                pn_cids = [c["id"] for c in cols if isinstance(c, dict) and pn_col_re.search(str(c.get("name") or ""))]
                if not pn_cids and is_part_sheet:
                    pn_cids = [c["id"] for c in cols if isinstance(c, dict) and loose_part_col_re.search(str(c.get("name") or ""))]
                if not pn_cids:
                    continue

                if not rows:
                    continue
                name_cids = [c["id"] for c in cols if isinstance(c, dict) and c["id"] not in pn_cids and name_col_re.search(str(c.get("name") or ""))]
                mfg_cids = [c["id"] for c in cols if isinstance(c, dict) and mfg_col_re.search(str(c.get("name") or ""))]
                eq_cids = [c["id"] for c in cols if isinstance(c, dict) and eq_col_re.search(str(c.get("name") or ""))]
                unit_cids = [c["id"] for c in cols if isinstance(c, dict) and unit_col_re.search(str(c.get("name") or ""))]
                url_cids = [c["id"] for c in cols if isinstance(c, dict) and (c.get("type") == "link" or url_col_re.search(str(c.get("name") or "")))]
                note_cids = [c["id"] for c in cols if isinstance(c, dict) and note_col_re.search(str(c.get("name") or ""))]

                raw_items = []
                for rr in rows:
                    try:
                        vals = json.loads(rr["values_json"] or "{}")
                    except Exception:
                        continue
                    if not isinstance(vals, dict):
                        continue
                    codes = []
                    for cid in pn_cids:
                        codes.extend(_extract_import_part_codes(vals.get(cid)))
                    if not codes:
                        continue
                    ctx_bits = [str(vals.get(cid) or "").strip() for cid in (unit_cids + note_cids) if str(vals.get(cid) or "").strip()]
                    url_bits = [str(vals.get(cid) or "").strip() for cid in url_cids if "http" in str(vals.get(cid) or "")]
                    for code in codes:
                        raw_items.append({
                            "part_number": code,
                            "name": next((str(vals.get(cid) or "").strip() for cid in name_cids if str(vals.get(cid) or "").strip()), ""),
                            "manufacturer": next((str(vals.get(cid) or "").strip() for cid in mfg_cids if str(vals.get(cid) or "").strip()), ""),
                            "equipment_type": next((str(vals.get(cid) or "").strip() for cid in eq_cids if str(vals.get(cid) or "").strip()), ""),
                            "related_context": " · ".join(ctx_bits[:3]),
                            "source_urls": "\n".join(url_bits[:2]),
                        })
                built = _finalize_source(f"fleet_sheet:{sh['id']}", "fleet_sheet", sname or "Fleet Sheet", raw_items)
                if built:
                    sources.append(built)
        except Exception as exc:
            logger.warning("Fleet Sheets import discovery skipped: %s", exc)

        # 3. Cases (replaced part numbers recorded on maintenance cases)
        try:
            case_items: list[dict] = []
            for c in load_cases():
                if is_history_test_case(c) or is_test_group_name(c.get("group_name") or c.get("group") or ""):
                    continue
                rd = c.get("report_data") if isinstance(c.get("report_data"), dict) else {}
                codes = []
                for raw_val in (c.get("part_number"), c.get("replaced_part_numbers"), c.get("replaced_parts"), rd.get("part_number"), rd.get("replaced_part_numbers")):
                    codes.extend(_extract_import_part_codes(raw_val))
                if not codes:
                    continue
                unit = str(c.get("unit_number") or "").strip()
                issue = str(c.get("issue_text") or c.get("description") or "").strip()[:120]
                ctx = " · ".join(x for x in (f"Unit {unit}" if unit else "", issue) if x)
                for code in codes:
                    case_items.append({
                        "part_number": code,
                        "name": "",
                        "manufacturer": "",
                        "equipment_type": str(c.get("vehicle_type") or ""),
                        "related_context": ctx,
                        "source_urls": "",
                    })
            built = _finalize_source("cases:replaced_parts", "cases", "Cases — Replaced Parts", case_items)
            if built:
                sources.append(built)
        except Exception as exc:
            logger.warning("Cases import discovery skipped: %s", exc)

        # Prioritize lists with new items first
        sources.sort(key=lambda s: (0 if s["new_count"] > 0 else 1, -s["new_count"], -s["total_unique"]))
        return sources


    def _import_busy_response(active_lock: dict):
        who = active_lock.get("actor_name") or "Another user"
        total = int(active_lock.get("total") or 0)
        processed = int(active_lock.get("processed") or 0)
        progress = f" ({processed} of {total} processed)" if total > 0 else ""
        return jsonify({
            "ok": False,
            "code": "import_in_progress",
            "error": f"{who} is already importing parts{progress}. Please wait until the current import finishes.",
            "active_import": active_lock,
        }), 409


    @app.route("/api/parts-manual/import-job", methods=["GET","POST"])
    def api_parts_manual_import_job():
        user=session.get("user")
        if not user:
            return jsonify(ok=False,error="unauthorized"),401

        if native and _current_viewer_role(user) not in ("developer","super_admin"):
            return jsonify(ok=False,error="Manager access required for cross-sheet imports"),403
        actor_id=str(user.get("id") or "")
        actor_name=str(user.get("name") or user.get("first_name") or user.get("username") or "Agent")[:80]
        if request.method=="GET":
            return jsonify(ok=True,job=jobs.latest(actor_id),active_import=store.get_import_lock())
        body=request.get_json(silent=True) or {}
        try:
            action=body.get("action","start")
            if action=="stop":
                return jsonify(ok=True,job=jobs.stop(actor_id,str(body.get("job_id") or "")))
            if action=="retry":
                job=jobs.retry(actor_id,actor_name,str(body.get("job_id") or ""))
            elif action=="start":
                ids=body.get("source_ids")
                if not isinstance(ids,list) or not ids or any(not isinstance(i,str) for i in ids):
                    return jsonify(ok=False,error="Select at least one list"),400
                selected=[source for source in _discover_part_import_sources() if source["id"] in set(ids)]
                if len(selected)!=len(set(ids)):
                    return jsonify(ok=False,error="Selected lists changed. Refresh the selection."),409
                seen=set()
                items=[]
                skipped=0
                for source in selected:
                    for item in source["items"]:
                        key=normalize_part_number(item["part_number"])
                        if item.get("already_exists") or key in seen:
                            skipped+=1
                            continue
                        seen.add(key)
                        items.append(item)
                if not items:
                    return jsonify(ok=False,error="All selected parts are already in the catalog"),400
                job=jobs.create(actor_id,actor_name,selected[0]["name"] if len(selected)==1 else f"{len(selected)} selected lists",items,skipped)
            else:
                return jsonify(ok=False,error="Unknown import action"),400
            if not native:
                jobs.start_worker(_parts_manual_ai_call if ai_configured() else None)
            return jsonify(ok=True,job=job),202
        except ValueError as exc:
            return jsonify(ok=False,error=str(exc)),409


    @app.route("/api/parts-manual/import-status", methods=["GET"])
    def api_parts_manual_import_status():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        return jsonify({"ok": True, "active_import": pm_store.get_import_lock()})


    @app.route("/api/parts-manual/import-lock", methods=["POST"])
    def api_parts_manual_import_lock():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        if native:
            return jsonify(ok=False,error="Use the durable import job endpoint."),409

        body = request.get_json(silent=True) or {}
        actor_id = str(user.get("id") or "")
        actor_name = str(user.get("name") or user.get("first_name") or user.get("username") or "Agent").strip()
        source_name = str(body.get("source_name") or "Parts List").strip()
        try:
            total = max(0, int(body.get("total") or 0))
        except Exception:
            total = 0
        acquired, token, info = pm_store.acquire_import_lock(actor_id, actor_name, source_name, total)
        if not acquired:
            return _import_busy_response(info)
        return jsonify({"ok": True, "lock_token": token, "active_import": info})


    @app.route("/api/parts-manual/import-unlock", methods=["POST"])
    def api_parts_manual_import_unlock():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        if native:
            return jsonify(ok=False,error="Use the durable import job endpoint."),409

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            try:
                body = json.loads(request.get_data(as_text=True) or "{}")
            except Exception:
                body = {}
        token = str((body or {}).get("lock_token") or "").strip()
        actor_id = str(user.get("id") or "")
        released = pm_store.release_import_lock(lock_token=token, actor_id=actor_id)
        return jsonify({"ok": True, "released": released})


    @app.route("/api/parts-manual/import-sources", methods=["GET"])
    def api_parts_manual_import_sources():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401

        if native and _current_viewer_role(user) not in ("developer","super_admin"):
            return jsonify(ok=False,error="Manager access required for cross-sheet imports"),403
        active_import = pm_store.get_import_lock()
        if active_import:
            return jsonify({"ok": True, "sources": [], "total_sources": 0, "active_import": active_import})
        sources = _discover_part_import_sources()
        return jsonify({"ok": True, "sources": sources, "total_sources": len(sources), "active_import": None})


    @app.route("/api/parts-manual/import-item", methods=["POST"])
    def api_parts_manual_import_item():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        if native:
            return jsonify(ok=False,error="Use the durable import job endpoint."),409
        body = request.get_json(silent=True) or {}
        pn = str(body.get("part_number") or "").strip()
        if not pn:
            return jsonify({"ok": False, "error": "Part number is required"}), 400

        from backend.ai.parts_ai_lookup import enrich_part_with_ai

        lock_token = str(body.get("lock_token") or "").strip()
        ok_lock, active_info = pm_store.verify_and_touch_import_lock(lock_token)
        if not ok_lock and active_info:
            return _import_busy_response(active_info)

        existing = pm_store.find_existing_part(pn)
        if existing:
            if lock_token:
                pm_store.verify_and_touch_import_lock(
                    lock_token,
                    processed=body.get("processed"),
                    imported=body.get("imported"),
                )
            return jsonify({"ok": True, "status": "duplicate", "item": present(existing)})

        ai_callable = _parts_manual_ai_call if (ai_configured()) else None
        try:
            res = enrich_part_with_ai(
                part_number=pn,
                name=str(body.get("name") or ""),
                manufacturer=str(body.get("manufacturer") or ""),
                category=str(body.get("category") or ""),
                equipment_type=str(body.get("equipment_type") or ""),
                related_context=str(body.get("related_context") or ""),
                notes=str(body.get("notes") or ""),
                source_urls=body.get("source_urls") or "",
                ai_fn=ai_callable, visual_registry=visuals,
                identity_lookup=getattr(catalog, "get_verified_identity", None),
            )
            draft = res["draft"]
            # Re-check after enrichment in case canonical OEM/PN matches an existing catalog item
            existing_after = pm_store.find_existing_part(draft.get("part_number") or pn)
            if existing_after:
                if lock_token:
                    pm_store.verify_and_touch_import_lock(
                        lock_token,
                        processed=body.get("processed"),
                        imported=body.get("imported"),
                    )
                return jsonify({"ok": True, "status": "duplicate", "item": present(existing_after)})
            actor_id = str(user.get("id") or "")
            actor_name = str(user.get("name") or user.get("first_name") or user.get("username") or "Agent").strip()
            created = pm_store.create_part(draft, actor_id=actor_id, actor_name=actor_name)
            if lock_token:
                pm_store.verify_and_touch_import_lock(
                    lock_token,
                    processed=body.get("processed"),
                    imported=(int(body.get("imported") or 0) + 1) if body.get("imported") is not None else None,
                )
            return jsonify({"ok": True, "status": "imported", "item": present(created)}), 201
        except Exception as exc:
            logger.exception("Parts manual import item failed for %s", pn)
            return jsonify({"ok": False, "error": str(exc) or "Import failed"}), 500

    return (_extract_import_part_codes, _discover_part_import_sources, _import_busy_response, api_parts_manual_import_job, api_parts_manual_import_status, api_parts_manual_import_lock, api_parts_manual_import_unlock, api_parts_manual_import_sources, api_parts_manual_import_item,)
