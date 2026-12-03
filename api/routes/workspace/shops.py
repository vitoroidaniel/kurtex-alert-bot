"""Live Board shops: explicit request and domain dependencies."""
from __future__ import annotations
import re
from flask import jsonify
from flask import request
from backend.core.case_snapshot import normalize as normalize_case
from backend.domains.board_signals import _IGNORED_SHOP_VALUES, _clean_shop, _parse_amount, _AI_GENERIC_SYMPTOM_TOKENS, _SHARED_SHOP_SYSTEMS, _equipment_family, _extract_state_codes, _ai_tokenize, _ai_extract_codes, _ai_detect_systems, _ai_extract_signals


def register_shops(*,
    app,
    load_cases,
    is_history_test_case,
    is_maintenance_report,
    _workspace_actor_read,
):
    @app.route("/api/workspace/shops", methods=["GET"])
    def api_workspace_shops():
        """Return deduplicated repair shop directory, optionally scored & filtered for a target case."""
        actor, error = _workspace_actor_read()
        if error:
            return error
        q = re.sub(r"\s+", " ", str(request.args.get("q") or "").strip().lower())
        q_terms = [t for t in q.split(" ") if t]
        try:
            limit = int(request.args.get("limit") or 80)
        except ValueError:
            limit = 80
        limit = max(1, min(limit, 150))

        target_case_id = str(request.args.get("case_id") or "").strip()
        context_only = str(request.args.get("context_only") or "").strip().lower() in ("1", "true", "yes")

        target_case = None
        all_cases = [normalize_case(raw_case) for raw_case in load_cases()]
        if target_case_id:
            for c in all_cases:
                if str(c.get("id") or "") == target_case_id or str(c.get("request_id") or "") == target_case_id:
                    target_case = c
                    break

        target_unit = str(request.args.get("unit_number") or (target_case or {}).get("unit_number") or "").strip().lower()
        target_vtype = str(request.args.get("vehicle_type") or (target_case or {}).get("vehicle_type") or "").strip().lower()
        target_family = _equipment_family(target_vtype)
        target_issue = " ".join(filter(None, [
            str(request.args.get("issue_text") or ""),
            str((target_case or {}).get("issue_text") or ""),
            str((target_case or {}).get("description") or ""),
            str((target_case or {}).get("part_number") or ""),
        ])).strip()
        target_pickup = str(request.args.get("pickup") or (target_case or {}).get("pickup") or "").strip()
        target_delivery = str(request.args.get("delivery") or (target_case or {}).get("delivery") or "").strip()
        target_location = str(request.args.get("location") or (target_case or {}).get("location") or "").strip()
        has_case_context = bool(target_case_id or target_case or target_unit or target_vtype or target_issue or target_pickup or target_delivery or target_location)

        target_tokens = _ai_tokenize(target_issue) if target_issue else set()
        target_systems, _ = _ai_detect_systems(target_issue, target_tokens) if target_issue else (set(), {})
        target_codes = _ai_extract_codes(target_issue) if target_issue else set()
        target_states = _extract_state_codes(target_pickup, target_delivery, target_location)

        buckets: dict[str, dict] = {}
        for c in all_cases:
            if not is_maintenance_report(c) or is_history_test_case(c):
                continue
            shop = _clean_shop(c.get("shop_info") or c.get("dealer_shop"))
            if not shop:
                continue
            canon = re.sub(r"[^a-z0-9]+", " ", shop.lower()).strip()
            if not canon or canon in _IGNORED_SHOP_VALUES:
                continue
            bucket = buckets.setdefault(
                canon,
                {
                    "shop_name": shop,
                    "count": 0,
                    "resolved_count": 0,
                    "amounts": [],
                    "last_used": "",
                    "vehicle_types": [],
                    "sample_units": [],
                    "sample_issue": "",
                    "states": set(),
                    "systems": set(),
                    "tokens": set(),
                    "codes": set(),
                    "records": [],
                },
            )
            bucket["count"] += 1
            if len(shop) > len(bucket["shop_name"]):
                bucket["shop_name"] = shop
            status = str(c.get("status") or "").strip().lower()
            is_res = status in ("done", "closed", "resolved")
            if is_res:
                bucket["resolved_count"] += 1
            amt = _parse_amount(c.get("amount"))
            if amt is not None:
                bucket["amounts"].append(amt)
            ts = str(c.get("closed_at") or c.get("updated_at") or c.get("reported_at") or c.get("opened_at") or "").strip()
            issue_txt = re.sub(r"\s+", " ", str(c.get("issue_text") or c.get("description") or "").strip())
            if ts > bucket["last_used"]:
                bucket["last_used"] = ts
                if issue_txt:
                    bucket["sample_issue"] = issue_txt[:80]
            vtype = str(c.get("vehicle_type") or "").strip().lower()
            if vtype and vtype not in bucket["vehicle_types"] and len(bucket["vehicle_types"]) < 4:
                bucket["vehicle_types"].append(vtype)
            unit_num = str(c.get("unit_number") or "").strip()
            if unit_num and unit_num not in bucket["sample_units"] and len(bucket["sample_units"]) < 3:
                bucket["sample_units"].append(unit_num)
            if not bucket["sample_issue"] and issue_txt:
                bucket["sample_issue"] = issue_txt[:80]

            c_sig = _ai_extract_signals(c)
            bucket["states"].update(_extract_state_codes(shop, c.get("location"), c.get("pickup"), c.get("delivery")))
            bucket["systems"].update(c_sig["systems"])
            bucket["tokens"].update(c_sig["all_tokens"])
            bucket["codes"].update(c_sig["codes"])
            if len(bucket["records"]) < 8:
                bucket["records"].append({
                    "unit": unit_num,
                    "vehicle_type": vtype,
                    "issue": issue_txt[:80],
                    "systems": sorted(c_sig["systems"]),
                    "resolved": is_res,
                    "ts": ts,
                })

        results = []
        for b in buckets.values():
            hay = " ".join([
                b["shop_name"].lower(),
                " ".join(b["vehicle_types"]),
                " ".join(sorted(b["states"])).lower(),
                " ".join(sorted(b["systems"])).lower(),
                " ".join(b["sample_units"]).lower(),
                b["sample_issue"].lower(),
            ])
            if q_terms and not all(term in hay for term in q_terms):
                continue

            relevance_score = 0
            match_reasons: list[str] = []
            matched_unit = ""
            matched_issue = ""

            if has_case_context:
                same_unit_rec = None
                if target_unit:
                    same_unit_rec = next((r for r in b["records"] if r["unit"].lower() == target_unit), None)
                    if same_unit_rec or any(u.lower() == target_unit for u in b["sample_units"]):
                        relevance_score += 12
                        matched_unit = target_unit.upper()
                        matched_issue = (same_unit_rec or {}).get("issue", "")
                        match_reasons.append(f"Serviced Unit {matched_unit}")

                overlap_states = sorted(target_states & b["states"])
                if overlap_states:
                    relevance_score += 6
                    match_reasons.append(f"Route state {', '.join(overlap_states[:2])}")

                b_families = {_equipment_family(v) for v in b["vehicle_types"] if _equipment_family(v)}
                same_family = bool(target_family and target_family in b_families)
                family_conflict = bool(target_family and b_families and target_family not in b_families)

                overlap_codes = sorted(target_codes & b["codes"])
                if overlap_codes:
                    relevance_score += 8
                    match_reasons.append(f"Code {', '.join(overlap_codes[:2])}")

                overlap_sys = sorted(target_systems & b["systems"])
                specific_tok = {t for t in (target_tokens & b["tokens"]) if t not in _AI_GENERIC_SYMPTOM_TOKENS}

                if not (
                    family_conflict
                    and not same_unit_rec
                    and not overlap_codes
                    and not (set(overlap_sys) & _SHARED_SHOP_SYSTEMS)
                    and not overlap_states
                ):
                    if overlap_sys:
                        relevance_score += 4 * len(overlap_sys)
                        if same_family:
                            relevance_score += 2
                        match_reasons.append("Matched " + ", ".join(overlap_sys[:2]))
                    if len(specific_tok) >= 2:
                        relevance_score += 3 + len(specific_tok)
                    elif same_family and len(specific_tok) >= 1 and (not target_systems or not b["systems"] or overlap_sys):
                        relevance_score += 3

                    if not matched_issue and (overlap_sys or overlap_codes or len(specific_tok) >= 2):
                        best_rec = next(
                            (r for r in b["records"] if (not target_family or _equipment_family(r["vehicle_type"]) == target_family) and (set(r["systems"]) & set(overlap_sys))),
                            None,
                        )
                        if best_rec:
                            matched_issue = best_rec["issue"]

                # When opening autocomplete without typing a search query (`not q_terms`) inside a specific case,
                # NEVER push unrelated historical shops (like another unit's Reefer job on a Truck case).
                if not q_terms and (bool(target_case_id) or context_only):
                    if relevance_score < 5:
                        continue

            amts = b["amounts"]
            results.append({
                "shop_name": b["shop_name"],
                "count": b["count"],
                "resolved_count": b["resolved_count"],
                "avg_amount": round(sum(amts) / len(amts), 2) if amts else None,
                "last_used": b["last_used"],
                "vehicle_types": b["vehicle_types"],
                "sample_units": b["sample_units"],
                "sample_issue": b["sample_issue"],
                "states": sorted(b["states"]),
                "systems": sorted(b["systems"]),
                "records": b["records"][:5],
                "relevance_score": relevance_score,
                "match_reasons": match_reasons,
                "matched_unit": matched_unit,
                "matched_issue": matched_issue,
            })

        results.sort(
            key=lambda x: (x["relevance_score"], x["resolved_count"] * 2 + x["count"], x["last_used"], len(x["shop_name"])),
            reverse=True,
        )
        return jsonify({
            "ok": True,
            "shops": results[:limit],
            "total": len(results),
        })

    return (
        api_workspace_shops,
    )
