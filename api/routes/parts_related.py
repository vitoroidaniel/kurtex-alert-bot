"""Parts Manual related routes; explicit dependencies preserve the server contract."""
import json
import os
import re
import time
import urllib.request
from flask import Response, jsonify, request, session


def register(app, load_cases, is_history_test_case, is_test_group_name, serialize_case, *, part_lookup=None):
    if part_lookup is None:
        from backend.storage.parts_manual_store import get_part as part_lookup
    def _find_cases_by_part_numbers(part_number: str = "", oem_numbers=None, limit: int = 8) -> list[dict]:
        from backend.ai.parts_ai_lookup import _text_matches_part_number
        from backend.storage.parts_manual_store import normalize_part_number

        raw_codes: list[str] = []
        if part_number:
            raw_codes.append(str(part_number).strip())
        if isinstance(oem_numbers, str):
            raw_codes.extend(x.strip() for x in re.split(r"[\r\n,]+", oem_numbers) if x.strip())
        elif isinstance(oem_numbers, list):
            raw_codes.extend(str(x or "").strip() for x in oem_numbers if str(x or "").strip())

        codes: list[str] = []
        seen_norm: set[str] = set()
        for code in raw_codes:
            norm = normalize_part_number(code)
            if len(norm) < 4 or norm in seen_norm:
                continue
            seen_norm.add(norm)
            codes.append(code)
        if not codes:
            return []

        def _flatten(val) -> str:
            if not val:
                return ""
            if isinstance(val, list):
                parts = []
                for item in val:
                    if isinstance(item, dict):
                        parts.append(" ".join(str(v or "") for v in item.values()))
                    else:
                        parts.append(str(item or ""))
                return " ".join(parts)
            if isinstance(val, dict):
                return " ".join(str(v or "") for v in val.values())
            return str(val)

        matches: list[tuple[int, str, dict]] = []
        for c in load_cases():
            if is_history_test_case(c) or is_test_group_name(c.get("group_name") or c.get("group") or ""):
                continue
            rd = c.get("report_data") if isinstance(c.get("report_data"), dict) else {}
            primary_blob = " ".join(filter(None, [
                _flatten(c.get("part_number")),
                _flatten(c.get("replaced_part_numbers")),
                _flatten(c.get("parts_replaced")),
                _flatten(c.get("replaced_parts")),
                _flatten(rd.get("part_number")),
                _flatten(rd.get("replaced_part_numbers")),
                _flatten(rd.get("parts_replaced")),
                _flatten(rd.get("replaced_parts")),
            ]))
            secondary_blob = " ".join(filter(None, [
                _flatten(c.get("resolution")),
                _flatten(c.get("solution")),
                _flatten(c.get("close_notes")),
                _flatten(c.get("closing_notes")),
                _flatten(c.get("resolution_notes")),
                _flatten(c.get("issue_text")),
                _flatten(c.get("description")),
                _flatten(c.get("notes")),
                _flatten(c.get("comments")),
                _flatten(c.get("workspace_notes")),
            ]))

            primary_hits = [code for code in codes if primary_blob and _text_matches_part_number(code, primary_blob)]
            secondary_hits = [code for code in codes if code not in primary_hits and secondary_blob and _text_matches_part_number(code, secondary_blob)]
            if not primary_hits and not secondary_hits:
                continue

            ser = serialize_case(c)
            resolution_txt = str(
                c.get("resolution") or c.get("solution") or c.get("close_notes")
                or c.get("closing_notes") or c.get("resolution_notes") or ""
            ).strip()
            replaced_txt = str(
                c.get("replaced_part_numbers") or c.get("part_number") or rd.get("part_number") or ""
            ).strip()
            ser["resolution"] = resolution_txt[:220]
            ser["replaced_part_numbers"] = replaced_txt[:140]
            ser["matched_codes"] = (primary_hits + secondary_hits)[:4]
            ser["match_source"] = "replaced_part" if primary_hits else "case_notes"
            priority_rank = 2 if primary_hits else 1
            matches.append((priority_rank, str(c.get("opened_at") or ""), ser))

        matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in matches[:max(1, min(limit, 20))]]


    @app.route("/api/parts-manual/similar-cases", methods=["GET"])
    def api_parts_manual_similar_cases_query():
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        pn = (request.args.get("part_number") or "").strip()
        oem = (request.args.get("oem") or "").strip()
        items = _find_cases_by_part_numbers(pn, oem, limit=8)
        return jsonify({"ok": True, "items": items, "total": len(items)})


    @app.route("/api/parts-manual/<part_id>/similar-cases", methods=["GET"])
    def api_parts_manual_similar_cases(part_id):
        user = session.get("user")
        if not user:
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        existing = part_lookup(part_id)
        if not existing:
            return jsonify({"ok": False, "error": "Part not found"}), 404
        items = _find_cases_by_part_numbers(
            existing.get("part_number") or "",
            existing.get("oem_numbers") or [],
            limit=8,
        )
        from backend.ai.parts_fleet_costs import matched_expense_lines
        return jsonify(ok=True, items=items, total=len(items),
                       matched_expense_lines=matched_expense_lines(items,existing.get("part_number") or ""))


    return (_find_cases_by_part_numbers, api_parts_manual_similar_cases_query, api_parts_manual_similar_cases,)
