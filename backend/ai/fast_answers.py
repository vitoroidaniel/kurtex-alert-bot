"""ai fast answers: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import re
from collections import Counter
from backend.ai.ai_intent import classify_task
from backend.ai.maintenance_ai import tokens
from backend.core.app_time import chicago_date_str
from backend.storage import case_store
from flask import g
from flask import request
from backend.core.test_case_rules import is_test_group_name


def register_ai_fast_answers(*,
    logger,
    is_testing,
    is_history_test_case,
    load_cases,
    _sanitize_md_text,
    _is_fleet_recent_candidate,
    _ai_case_record,
    _parse_case_amount_usd,
    _compute_ai_fleet_analytics,
    _ai_relevant_cases,
    _ai_clip,
    _extract_excluded_unit,
    _resolve_conversational_context,
    _maintenance_tokens,
    _NEGATED_UNIT_RE,
):
    _HOWTO_DIAGNOSTIC_RE = re.compile(
        r'\b(?:how\s+(?:to|do\s+i|can\s+i|should\s+i|would\s+you)|'
        r'what\s+(?:causes|should\s+(?:i|we)|to\s+check|is\s+the\s+(?:fix|procedure|root\s+cause|issue|problem|pattern)|went\s+wrong|happened|does\s+this\s+mean|are\s+the\s+(?:next\s+steps|causes|recommendations))|'
        r'why\s+(?:is|does|would|did|are|keeps?)|should\s+(?:i|we|the\s+driver)|'
        r'analy[sz]\w*|summariz\w*|summary|root\s+cause|recommend\w*|next\s+(?:maintenance\s+)?steps?|'
        r'suggest\w*|advis\w*|explain\w*|diagnos\w*|troubleshoot\w*|prevent\w*|action\s+plan|'
        r'pattern|recurring|compare|finding|opinion|fix\b|repair\s+(?:plan|steps|advice|procedure)|'
        r'torque\s+spec|wiring\s+diagram|pinout|fault\s+code|spn\s*\d+|fmi\s*\d+|dtc\b|alarm\s+code)\b',
        re.I,
    )
    _MOST_RECENT_FOLLOWUP_RE = re.compile(
        r'\b(?:most\s+recent\s+(?:one|case|record|issue)|latest\s+(?:one|case|record|issue)|'
        r'(?:first|last|newest)\s+(?:one|case|record)|what\s+issue\s+was\s+(?:the\s+)?(?:most\s+recent|latest|last|first)|'
        r'(?:most\s+recent|latest|last)\s+one\s+was\s+about)\b',
        re.I,
    )
    _CASE_LIST_INTENT_RE = re.compile(
        r'\b(?:cases?|history|records?|recent|latest|open\s+cases?|closed\s+cases?|past\s+repairs?|'
        r'find\s+me|show\s+me|list|check\s+unit|u\s+sure|are\s+you\s+sure|how\s+many\s+cases)\b',
        re.I,
    )


    def _extract_requested_case_count(text):
        raw = str(text or "")
        m = re.search(
            r'\b(\d{1,2})\s+(?:recent|latest|last|past|similar|open|closed|active|current|fleet|historical|history|top|more|new)?\s*(?:cases?|records?|issues?|reports?)\b',
            raw,
            re.I,
        )
        if m:
            return int(m.group(1))
        m2 = re.search(
            r'\b(?:current|latest|last|recent|top|only|just|i\s+said(?:\s+current|\s+last|\s+recent)?)\s+(\d{1,2})\b',
            raw,
            re.I,
        )
        if m2:
            return int(m2.group(1))
        return 0


    def _format_fast_case_bullet(idx, r, include_unit=False):
        status_raw = str(r.get("status") or "open").strip().lower()
        status_lbl = status_raw.upper()
        opened_lbl = r.get("opened") or "Date N/A"
        issue_lbl = _ai_clip(_sanitize_md_text(r.get("issue") or r.get("description") or "Maintenance report"), 180)
        unit_val = _sanitize_md_text(r.get("unit") or "")
        unit_prefix = f"**Unit {unit_val}** · " if (include_unit and unit_val) else ""
        line1 = f"{idx}. {unit_prefix}**{issue_lbl}** · `{status_lbl}` · {opened_lbl}"
        meta_parts = []
        who = " · ".join(x for x in (r.get("driver"), r.get("group")) if x and x != "—")
        if who:
            meta_parts.append(f"Driver / Group: {who}")
        if r.get("resolution"):
            meta_parts.append(f"Fix: {_ai_clip(r['resolution'], 180)}")
        if r.get("notes"):
            meta_parts.append(f"Notes: {_ai_clip(r['notes'], 140)}")
        if status_raw == "done":
            closer = r.get("solved_by") or r.get("agent")
            if closer:
                meta_parts.append(f"Closed by: {closer}")
        else:
            assignee = r.get("agent") or r.get("solved_by")
            if assignee:
                meta_parts.append(f"Assigned: {assignee}")
        if meta_parts:
            return line1 + "\n   - " + " · ".join(meta_parts)
        return line1


    _FAST_GREETING_RE = re.compile(
        r'^(?:hi|hello|hey|yo|sup|good\s+(?:morning|afternoon|evening)|salut|bun[aă]|привет|здравствуйте|hola|buenos\s+d[ií]as|'
        r'help|what\s+can\s+you\s+do|who\s+are\s+you|how\s+does\s+this\s+work)[\s!.,?]*$',
        re.I,
    )


    _ANALYTICS_DEEP_LLM_RE = re.compile(
        r'\b(?:analy[sz]\w*|recommend\w*|why\b|root\s+cause|suggest\w*|explain\w*|compare|action\s+plan|prevent\w*)\b',
        re.I,
    )
    _COST_THRESHOLD_RE = re.compile(
        r'\b(under|below|less\s+than|over|above|more\s+than)\s*\$?\s*(\d{2,5})\b',
        re.I,
    )


    def _try_fast_analytics_answer(raw_msg, all_cases):
        """Return a verified, exact deterministic analytics answer for fleet spend/breakdown queries."""
        q = re.sub(r'\[Live Board Summary\][\s\S]*$', '', str(raw_msg or ''), flags=re.I).strip()
        if not q or len(q.split()) > 14 or _ANALYTICS_DEEP_LLM_RE.search(q):
            return None, None
        q_low = q.lower()
        task = classify_task(q)
        if task != "analytics":
            return None, None

        analytics = _compute_ai_fleet_analytics(all_cases)
        if not all_cases:
            return None, None

        only_active = bool(re.search(r'\b(?:active|live\s+board|on\s+(?:the\s+)?board|open)\b', q_low)) and ("closed" not in q_low and "all" not in q_low)
        priced = [p for p in analytics["priced_cases"] if (not only_active or p["is_active"])]
        scope_lbl = "active Live Board cases" if only_active else "all non-test Kurtex cases"

        has_under = bool(re.search(r'\b(?:under|below|less\s+than)\b', q_low))
        has_over = bool(re.search(r'\b(?:over|above|more\s+than)\b', q_low))
        thresh_match = _COST_THRESHOLD_RE.search(q_low)

        # 1. Both tiers or general spend / most expensive query
        if (has_under and has_over) or any(w in q_low for w in ("most expensive", "highest cost", "highest spend", "spend breakdown", "cost breakdown", "repair spend", "total spend", "how much spent")):
            if not priced:
                return f"No recorded USD repair amounts were found across **{scope_lbl}** ({analytics['total_cases']} cases checked).", ""
            total_amt = round(sum(p["cost"] for p in priced), 2)
            avg_amt = round(total_amt / len(priced), 2)
            u500 = [p for p in priced if p["cost"] < 500.0]
            o500 = sorted([p for p in priced if p["cost"] >= 500.0], key=lambda x: (-x["cost"], x["opened_raw"]))
            lines = [
                f"**Fleet Repair Spend Breakdown** ({len(priced)} priced records across {scope_lbl}; total **${total_amt:,.2f}**, avg **${avg_amt:,.2f}**):",
                f"- **Under $500:** **{len(u500)}** case(s) · **${sum(p['cost'] for p in u500):,.2f}**",
                f"- **$500 and Over:** **{len(o500)}** case(s) · **${sum(p['cost'] for p in o500):,.2f}**",
            ]
            top_list = sorted(priced, key=lambda x: (-x["cost"], x["opened_raw"]))[:8]
            if top_list:
                lines.append("\n**Highest Recorded Repairs:**")
                for i, p in enumerate(top_list, 1):
                    shop_txt = f" · Shop: {p['shop']}" if p["shop"] else ""
                    lines.append(f"{i}. **Unit {p['unit']}** — **${p['cost']:,.2f}** · `{p['status'].upper()}` · {p['issue']}{shop_txt}")
            if analytics["top_shops"]:
                lines.append("\n**Top Shops by Spend:**")
                for s in analytics["top_shops"][:4]:
                    lines.append(f"- **{s['shop']}**: {s['count']} case(s) · **${s['spend']:,.2f}**")
            return "\n".join(lines), ""

        # 2. Specific dollar threshold ("under $500", "under 500", "over $500", "over 500", etc.)
        if thresh_match:
            op_word = thresh_match.group(1).lower()
            threshold = float(thresh_match.group(2))
            is_under = op_word in ("under", "below", "less than")
            if is_under:
                matches = sorted([p for p in priced if p["cost"] < threshold], key=lambda x: (x["opened_raw"], x["cost"]), reverse=True)
                tier_label = f"Under ${threshold:,.0f}"
            else:
                matches = sorted([p for p in priced if p["cost"] >= threshold], key=lambda x: (-x["cost"], x["opened_raw"]))
                tier_label = f"${threshold:,.0f} and Over"
            if not matches:
                return (
                    f"**0 recorded cases** {tier_label.lower()} across **{scope_lbl}** "
                    f"({len(priced)} priced cases checked out of {analytics['total_cases']} total)."
                ), ""
            tier_total = round(sum(p["cost"] for p in matches), 2)
            shown = matches[:12]
            header = (
                f"**{len(matches)} repair case{'s' if len(matches) != 1 else ''} {tier_label}** across **{scope_lbl}** "
                f"(combined spend **${tier_total:,.2f}**; showing {len(shown)}):"
            )
            lines = [header, ""]
            for i, p in enumerate(shown, 1):
                shop_txt = f" · Shop: {p['shop']}" if p["shop"] else ""
                opened_txt = f" · {p['opened']}" if p["opened"] else ""
                lines.append(f"{i}. **Unit {p['unit']}** — **${p['cost']:,.2f}** · `{p['status'].upper()}` · {p['issue']}{shop_txt}{opened_txt}")
            return "\n".join(lines), ""

        # 3. Top broken trucks / trailers / reefers / repeat units
        wants_trucks = "truck" in q_low
        wants_trailers = "trailer" in q_low
        wants_reefers = "reefer" in q_low
        if wants_trucks and not wants_trailers and not wants_reefers:
            ranked = analytics["top_trucks"]
            label = "Trucks"
        elif wants_trailers and not wants_trucks:
            ranked = analytics["top_trailers"]
            label = "Trailers"
        elif wants_reefers and not wants_trucks:
            ranked = analytics["top_reefers"]
            label = "Reefers"
        else:
            ranked = analytics["top_all_units"]
            label = "Units"
        if not ranked:
            return f"No recorded breakdown frequency data found across **{analytics['total_cases']}** Kurtex cases.", ""
        shown = ranked[:8]
        lines = [
            f"**{label} With Most Breakdowns** (from **{analytics['total_cases']}** verified non-test Kurtex cases · **{analytics['active_cases']}** currently active):",
            "",
        ]
        for i, u in enumerate(shown, 1):
            act_note = f" ({u['active_count']} active)" if u["active_count"] else ""
            spend_note = f" · **${u['spend']:,.2f}** logged" if u["spend"] > 0 else ""
            vt_note = f" [{u['vtype']}]" if (label == "Units" and u["vtype"]) else ""
            latest = f" — Latest: {u['latest_issue']}" if u["latest_issue"] else ""
            lines.append(f"{i}. **Unit {u['unit']}**{vt_note} — **{u['count']} breakdown{'s' if u['count'] != 1 else ''}**{act_note}{spend_note}{latest}")
        return "\n".join(lines), ""


    _BOARD_SUMMARY_QUERY_RE = re.compile(
        r'^(?:(?:give\s+me\s+(?:a\s+)?|show\s+(?:me\s+)?(?:the\s+)?)?'
        r'(?:summarize\s+(?:the\s+)?(?:active\s+|today\'?s\s+)?(?:live\s+)?board(?:\s+breakdowns)?(?:\s+for\s+today)?|'
        r'summarize\s+active\s+breakdowns(?:\s+on\s+the\s+board)?(?:\s+by\s+priority\s+and\s+shop)?(?:\s+for\s+today)?|'
        r'(?:today\'?s\s+|todays\s+|daily\s+|live\s+|active\s+)?board\s+(?:summary|overview)(?:\s+(?:for\s+)?today)?|'
        r'active\s+breakdowns\s+summary))[\s?.!]*$',
        re.I,
    )


    def _strip_live_board_context(value):
        raw = str(value or "")
        cleaned = re.sub(r'\n*\[Live Board Summary\][\s\S]*$', '', raw, flags=re.I).strip()
        return cleaned or raw.strip()


    def _try_fast_board_summary_answer(raw_msg, all_cases):
        """Build a crisp, grouped Markdown Live Board summary (headings + single-line bullets, zero inline blobs)."""
        q = _strip_live_board_context(raw_msg)
        if not q or not _BOARD_SUMMARY_QUERY_RE.match(q):
            return None, None
        active_statuses = {"open", "assigned", "reported", "missed"}
        pool = [
            _ai_case_record(c)
            for c in (all_cases or [])
            if isinstance(c, dict)
            and not is_testing(c)
            and not is_history_test_case(c)
            and not is_test_group_name(c.get("group_name") or c.get("group") or "")
            and not c.get("board_hidden")
            and str(c.get("status") or "").strip().lower() in active_statuses
        ]
        if not pool:
            return None, None

        high = [r for r in pool if r["priority"] == "high"]
        med = [r for r in pool if r["priority"] == "medium"]
        low = [r for r in pool if r["priority"] not in ("high", "medium")]
        in_shop = [r for r in pool if r["board_stage"] == "dealer_shop" or bool(r["shop"])]
        unassigned = [r for r in pool if not r["agent"] and not r["board_stage"]]
        priced = [(_parse_case_amount_usd(r["amount"]), r) for r in pool]
        priced = [(amt, r) for amt, r in priced if amt is not None]
        total_spend = sum(amt for amt, _ in priced)

        kpi_bits = [
            f"**{len(pool)} active cases**",
            f"**{len(high)} High**",
            f"**{len(med)} Medium**",
            f"**{len(low)} Low**",
            f"**{len(in_shop)} in Shop**",
            f"**{len(unassigned)} Unassigned**",
        ]
        if total_spend > 0:
            kpi_bits.append(f"**${total_spend:,.2f}** logged")
        lines = ["**Active Board Summary** — " + " · ".join(kpi_bits)]

        def _fmt_unit_bullet(r):
            u_lbl = r["unit"] or "No Unit"
            tags = []
            if r["type"]:
                tags.append(r["type"].capitalize())
            if r["priority"] in ("high", "medium"):
                tags.append(r["priority"].capitalize())
            if r["board_stage"]:
                tags.append(r["board_stage"].replace("_", " ").title())
            elif r["agent"]:
                tags.append(r["agent"])
            if r["shop"]:
                tags.append(r["shop"])
            amt_val = _parse_case_amount_usd(r["amount"])
            if amt_val is not None:
                tags.append(f"${amt_val:,.0f}" if amt_val.is_integer() else f"${amt_val:,.2f}")
            meta = f" ({' · '.join(tags)})" if tags else ""
            iss = _ai_clip(r["issue"] or r["description"] or "Active case", 95)
            return f"- **Unit {u_lbl}**{meta} — {iss}"

        if high:
            lines.append(f"\n### High Priority ({len(high)})")
            for r in high[:8]:
                lines.append(_fmt_unit_bullet(r))
            if len(high) > 8:
                lines.append(f"- *…plus {len(high) - 8} more high-priority case(s).*")

        shop_non_high = [r for r in in_shop if r["priority"] != "high"]
        if shop_non_high:
            lines.append(f"\n### In Shop / Dealer ({len(in_shop)} total)")
            for r in shop_non_high[:6]:
                lines.append(_fmt_unit_bullet(r))
            if len(shop_non_high) > 6:
                lines.append(f"- *…plus {len(shop_non_high) - 6} more unit(s) in shop.*")

        med_rest = [r for r in med if r not in in_shop]
        if med_rest:
            lines.append(f"\n### Medium Priority Highlights ({len(med)} total)")
            for r in med_rest[:5]:
                lines.append(_fmt_unit_bullet(r))
            if len(med_rest) > 5:
                lines.append(f"- *…plus {len(med_rest) - 5} more medium-priority case(s).*")

        stage_groups = Counter((r["board_stage"] or ("assigned" if r["agent"] else "unassigned")) for r in pool)
        lines.append("\n### Queue Breakdown")
        for st_key, cnt in stage_groups.most_common():
            st_lbl = "Assigned Agent Queue" if st_key == "assigned" else ("Unassigned" if st_key == "unassigned" else st_key.replace("_", " ").title())
            sample_units = [f"Unit {r['unit']}" for r in pool if (r["board_stage"] or ("assigned" if r["agent"] else "unassigned")) == st_key and r["unit"]][:4]
            sample_txt = f" ({', '.join(sample_units)}{', …' if cnt > 4 else ''})" if sample_units else ""
            lines.append(f"- **{st_lbl}:** **{cnt}**{sample_txt}")

        return "\n".join(lines), ""


    def _ai_live_board_cases():
        """Match the workspace board's reported, visible maintenance case scope."""
        return [c for c in load_cases() if isinstance(c, dict)
                and case_store.is_maintenance_report(c)
                and not is_testing(c) and not is_history_test_case(c)
                and not is_test_group_name(c.get("group_name") or c.get("group") or "")
                and not c.get("board_hidden") and c.get("status") == "reported"
                and not c.get("closed_at")
                and (chicago_date_str(c.get("reported_at")) or "") >= "2026-10-12"]

    def _ai_board_answer(message, cases):
        q = message.lower().strip()
        if _FAST_GREETING_RE.match(message):
            return "I can help with your current Live Board. Ask about active repairs, priority cases, repair costs or assignments."
        if not cases:
            return "There are no current maintenance cases on the Live Board."
        if _BOARD_SUMMARY_QUERY_RE.match(message):
            return _try_fast_board_summary_answer(message, cases)[0]
        from backend.ai.ranking import ranking_limit
        limit = ranking_limit(q)
        if any(term in q for term in ("most expensive", "highest cost", "highest priced", "costliest", "most costly", "cheapest", "lowest cost", "lowest priced")) and not re.search(r"\b(?:and|versus|vs|compare|by shop|shops|yesterday|last week|last month|historical|closed)\b", q):
            priced = [(amt, c) for c in cases if (amt := _parse_case_amount_usd(_ai_case_record(c)["amount"])) is not None]
            cheapest = any(term in q for term in ("cheapest", "lowest cost", "lowest priced"))
            priced.sort(key=lambda item: item[0], reverse=not cheapest)
            if not priced:
                return "No current board cases have recorded repair amounts."
            shown = priced[:limit]
            direction = "Lowest" if cheapest else "Highest"
            title = ("Cheapest repair" if cheapest else "Most expensive repair") if limit == 1 else f"{len(shown)} {direction.lower()} repair costs"
            lines = [f"### {title}", ""]
            for amt, c in shown:
                r = _ai_case_record(c)
                lines.extend([f"**Unit {r['unit'] or 'Unknown'}** · **$%s**" % format(amt, ",.2f"), _ai_clip(r["issue"] or "Maintenance issue", 160), ""])
            if len(shown) < limit: lines.append(f"Only {len(shown)} priced cases are available on the current board.")
            return "\n".join(lines)
        from backend.ai.board_spend import spending_answer
        spend_records = []
        for c in cases:
            rec = _ai_case_record(c)
            spend_records.append({"cost": _parse_case_amount_usd(rec["amount"]), "shop": rec["shop"]})
        compound = spending_answer(q, spend_records)
        if compound is not None:
            return compound
        # Do not let a single keyword swallow a compound or analytical request.
        if len(list(_COST_THRESHOLD_RE.finditer(q))) > 1 or re.search(r"\b(?:analy[sz]e|compare|why|trend|breakdown by|top shops)\b", q):
            return None
        threshold = _COST_THRESHOLD_RE.search(q)
        selected = None
        title = ""
        if threshold:
            value = float(threshold.group(2))
            under = threshold.group(1).lower() in ("under", "below", "less than")
            selected = [c for c in cases if (amt := _parse_case_amount_usd(c.get("amount"))) is not None
                        and (amt < value if under else amt >= value)]
            title = f"Repairs {'under' if under else 'at or above'} ${value:,.0f}"
        elif re.search(r'\b(?:broke|broken|breakdowns?|top trucks|top units)\b', q):
            records = [_ai_case_record(c) for c in cases]
            if "truck" in q:
                records = [r for r in records if str(r["type"]).lower() == "truck"]
            elif "trailer" in q:
                records = [r for r in records if str(r["type"]).lower() == "trailer"]
            grouped = {}
            for r in records:
                if r["unit"]:
                    grouped.setdefault(r["unit"], []).append(r)
            ranked = sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0]))
            if not ranked:
                return "No matching units have active cases on the Live Board."
            lines = ["### Active breakdowns", f"{len(records)} current cases across {len(ranked)} identified units. Ranked by current case count, not historical breakdown frequency.", ""]
            for unit, rows in ranked[:limit]:
                spend = sum(_parse_case_amount_usd(r["amount"]) or 0 for r in rows)
                lines.extend([f"**Unit {unit}** · {len(rows)} active case(s)" + (f" · ${spend:,.2f} logged" if spend else ""), _ai_clip(rows[0]["issue"] or "Maintenance issue", 180), ""])
            if len(ranked) > limit:
                lines.append(f"Showing {limit} of {len(ranked)} units.")
            return "\n".join(lines)
        elif "high priority" in q or "high-priority" in q:
            selected = [c for c in cases if _ai_case_record(c)["priority"] == "high"]
            title = "High-priority cases"
        elif "unassigned" in q:
            selected = [c for c in cases if not _ai_case_record(c)["agent"] and not _ai_case_record(c)["board_stage"]]
            title = "Unassigned cases"
        elif "in shop" in q:
            selected = [c for c in cases if _ai_case_record(c)["board_stage"] == "dealer_shop" or _ai_case_record(c)["shop"]]
            title = "Cases in shop"
        if selected is None:
            return None
        lines = [f"### {title}", f"{len(selected)} matching current board cases.", ""]
        for c in selected[:limit]:
            r = _ai_case_record(c)
            amt = _parse_case_amount_usd(r["amount"])
            lines.extend([f"**Unit {r['unit'] or 'Unknown'}**" + (f" · ${amt:,.2f}" if amt is not None else ""), _ai_clip(r["issue"] or "Maintenance issue", 180), ""])
        if len(selected) > limit:
            lines.append(f"Showing {limit} of {len(selected)} cases.")
        return "\n".join(lines)

    def _try_fast_case_query_answer(message, history):
        """Instant (<30ms) deterministic response for greetings, board summary, analytics lookups, unit case lookups, recent cases, negated unit filters, symptom searches, and most-recent follow-ups."""
        raw = str(message or "").strip()
        if not raw:
            return None, None
        q_only = _strip_live_board_context(raw)
        # Deterministic board summary check (clean grouped Markdown sections, never a wall of inline items)
        if _BOARD_SUMMARY_QUERY_RE.match(q_only):
            all_cases = [c for c in load_cases() if not is_testing(c)]
            ans_b, unit_b = _try_fast_board_summary_answer(raw, all_cases)
            if ans_b:
                return ans_b, unit_b
        # Deterministic fleet analytics check handles both standalone questions and Live Board context questions
        if any(k in q_only.lower() for k in ("broke", "broken", "500", "under ", "over ", "below ", "above ", "expensive", "spend", "repeat", "top truck", "top unit", "top trailer", "top reefer", "analytics")):
            all_cases = [c for c in load_cases() if not is_testing(c)]
            ans_a, unit_a = _try_fast_analytics_answer(raw, all_cases)
            if ans_a:
                return ans_a, unit_a
        if "[live board summary]" in raw.lower():
            return None, None
        if _FAST_GREETING_RE.match(raw):
            return (
                "**Kurtex Maintenance AI** is ready.\n\n"
                "- **Unit Case Search:** Enter a unit number (e.g. `Unit 308`, `R376`, `5 recent cases for R376`) to view verified maintenance history.\n"
                "- **Symptom & Repair Search:** Enter a symptom or component (e.g. `hub cap leak`, `air leak at gladhand`, `won't start`, `door hinges broken`).\n"
                "- **Fault Code Triage:** Paste an `SPN / FMI` or reefer alarm code for diagnostic checks."
            ), ""
        if _HOWTO_DIAGNOSTIC_RE.search(raw):
            return None, None
        # Long or multi-sentence analytical/conversational prompts should always go to the LLM with full case context.
        if len(raw.split()) > 12:
            return None, None

        all_cases = [c for c in load_cases() if not is_testing(c)]
        known_units = {str(c.get("unit_number") or "").strip().lower() for c in all_cases if str(c.get("unit_number") or "").strip()}
        excluded_unit = _extract_excluded_unit(raw, known_units)
        active_unit, _ = _resolve_conversational_context(raw, history, cases=all_cases)

        req_count = _extract_requested_case_count(raw)
        # If this turn is a negated-unit correction ("not related to unit 308") with no explicit count, carry the count from the prior user turn
        if not req_count and excluded_unit and history:
            for turn in reversed(history[-4:]):
                if turn.get("role") == "user":
                    prev_cnt = _extract_requested_case_count(turn.get("content") or "")
                    if prev_cnt:
                        req_count = prev_cnt
                    break
        # If this turn is a count-only correction ("i said current 2"), carry excluded_unit from the prior user turn if any
        if req_count and not excluded_unit and not active_unit and history:
            for turn in reversed(history[-4:]):
                if turn.get("role") == "user":
                    prev_excl = _extract_excluded_unit(turn.get("content") or "", known_units)
                    if prev_excl:
                        excluded_unit = prev_excl
                    break

        # 1. Follow-up asking specifically about the most recent / latest case ("the most recent one was about what issue?")
        if _MOST_RECENT_FOLLOWUP_RE.search(raw):
            if active_unit:
                u_low = active_unit.strip().lower()
                pool = [c for c in all_cases if str(c.get("unit_number") or "").strip().lower() == u_low]
                pool.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
                if not pool:
                    return f"**Unit {active_unit.upper()}** has **0 recorded maintenance cases** in the Kurtex database.", active_unit
                r0 = _ai_case_record(pool[0])
                st0 = str(r0["status"] or "open").strip().lower()
                lines = [
                    f"The most recent case for **Unit {active_unit.upper()}** (opened **{r0['opened'] or 'recently'}**, status `{st0.upper()}`) was about:",
                    f"- **Reported issue:** {r0['issue']}",
                ]
                who = " · ".join(x for x in (r0.get("driver"), r0.get("group")) if x)
                if who:
                    lines.append(f"- **Driver / Group:** {who}")
                if r0.get("resolution"):
                    lines.append(f"- **Recorded resolution:** {r0['resolution']}")
                if r0.get("notes"):
                    lines.append(f"- **Notes:** {r0['notes']}")
                if st0 == "done" and (r0.get("solved_by") or r0.get("agent")):
                    lines.append(f"- **Closed by:** {r0.get('solved_by') or r0.get('agent')}")
                elif st0 != "done" and (r0.get("agent") or r0.get("solved_by")):
                    lines.append(f"- **Assigned to:** {r0.get('agent') or r0.get('solved_by')}")
                return "\n".join(lines), active_unit
            else:
                ex_low = excluded_unit.strip().lower() if excluded_unit else ""
                pool = [
                    c for c in all_cases
                    if _is_fleet_recent_candidate(c)
                    and (not ex_low or str(c.get("unit_number") or "").strip().lower() != ex_low)
                ]
                pool.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
                if not pool:
                    return "No recorded maintenance cases were found in the Kurtex database.", ""
                r0 = _ai_case_record(pool[0])
                st0 = str(r0["status"] or "open").strip().lower()
                lines = [
                    f"The most recent fleet case is on **Unit {r0['unit'] or '—'}** (opened **{r0['opened'] or 'recently'}**, status `{st0.upper()}`):",
                    f"- **Reported issue:** {r0['issue']}",
                ]
                who = " · ".join(x for x in (r0.get("driver"), r0.get("group")) if x)
                if who:
                    lines.append(f"- **Driver / Group:** {who}")
                if st0 == "done" and (r0.get("solved_by") or r0.get("agent")):
                    lines.append(f"- **Closed by:** {r0.get('solved_by') or r0.get('agent')}")
                elif st0 != "done" and (r0.get("agent") or r0.get("solved_by")):
                    lines.append(f"- **Assigned to:** {r0.get('agent') or r0.get('solved_by')}")
                return "\n".join(lines), ""

        task = classify_task(raw)
        has_list_intent = bool(task == "history" or _CASE_LIST_INTENT_RE.search(raw) or req_count > 0 or excluded_unit)
        # Also trigger if the user just typed a unit number like "Unit 308" or "check unit 308" or "cases for R376"
        msg_NonUnit_tokens = tokens(raw) - {active_unit.lower() if active_unit else ""}
        is_bare_unit_lookup = bool(active_unit and len(msg_NonUnit_tokens) == 0)
        # Also trigger fast symptom case lookup if the user typed a short symptom/issue phrase (<= 6 words) and matching cases exist in DB
        is_short_symptom_lookup = bool(not active_unit and all_cases and 1 <= len(msg_NonUnit_tokens) <= 5 and len(raw.split()) <= 6)

        if not has_list_intent and not is_bare_unit_lookup and not is_short_symptom_lookup:
            return None, None

        # 2. Exact Unit Case History Lookup (when active_unit is present and no other symptom component filter is requested, or symptom filter within unit)
        if active_unit:
            u_low = active_unit.strip().lower()
            unit_cases = [c for c in all_cases if str(c.get("unit_number") or "").strip().lower() == u_low]
            unit_cases.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
            total = len(unit_cases)
            u_label = active_unit.upper()
            if total == 0:
                return (
                    f"**Unit {u_label}** has **0 recorded maintenance cases** in the Kurtex database.\n\n"
                    f"- Verify the unit number in Fleet Search or check open Live Board breakdowns."
                ), active_unit
            show_limit = min(max(req_count or 10, 1), 20)
            shown = unit_cases[:show_limit]
            if req_count and req_count > total:
                header = (
                    f"**Unit {u_label}** — Kurtex database contains **{total} recorded case{'s' if total != 1 else ''}** "
                    f"(you requested {req_count}; showing all **{total}** verified record{'s' if total != 1 else ''}, newest first):"
                )
            elif total <= len(shown):
                header = f"**Unit {u_label}** — **{total} recorded maintenance case{'s' if total != 1 else ''}** in Kurtex (newest first):"
            else:
                header = f"**Unit {u_label}** — Showing the **{len(shown)} most recent cases** out of **{total} total recorded** (newest first):"
            bullets = [_format_fast_case_bullet(i + 1, _ai_case_record(c), include_unit=False) for i, c in enumerate(shown)]
            return header + "\n\n" + "\n".join(bullets), active_unit

        # 3. Fleet-wide Recent Cases or Symptom Case Search (no active_unit, or negated unit e.g. "not related to unit 308, 5 recent cases")
        ex_low = excluded_unit.strip().lower() if excluded_unit else ""
        pool = [
            c for c in all_cases
            if _is_fleet_recent_candidate(c)
            and (not ex_low or str(c.get("unit_number") or "").strip().lower() != ex_low)
        ]
        if not pool:
            pool = [
                c for c in all_cases
                if not is_history_test_case(c)
                and not is_test_group_name(c.get("group_name") or c.get("group") or "")
                and (not ex_low or str(c.get("unit_number") or "").strip().lower() != ex_low)
            ]
        if re.search(r'\b(?:open|active)\s+cases?\b', raw, re.I):
            pool = [c for c in pool if str(c.get("status") or "").lower() in ("open", "assigned", "reported")]
        elif re.search(r'\b(?:closed|done)\s+cases?\b', raw, re.I):
            pool = [c for c in pool if str(c.get("status") or "").lower() == "done"]

        cleaned_for_symptoms = _NEGATED_UNIT_RE.sub(" ", raw)
        cleaned_for_symptoms = re.sub(r'\b(?:current|latest|last|recent|top|only|just|i\s+said(?:\s+current|\s+last|\s+recent)?)\s+\d{1,2}\b', ' ', cleaned_for_symptoms, flags=re.I)
        symptom_tokens = tokens(cleaned_for_symptoms) - ({excluded_unit.lower()} if excluded_unit else set())
        show_limit = min(max(req_count or 5, 1), 15)

        if symptom_tokens:
            matched = _ai_relevant_cases(raw, pool, show_limit)
            if not matched:
                if not has_list_intent:
                    return None, None
                return f"No matching fleet maintenance cases found for **{_ai_clip(raw, 80)}** in the Kurtex database.", ""
            matched.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
            excl_note = f" (excluding Unit {excluded_unit.upper()})" if excluded_unit else ""
            header = f"**{len(matched)} matching fleet maintenance case{'s' if len(matched) != 1 else ''}**{excl_note} (newest first):"
            bullets = [_format_fast_case_bullet(i + 1, _ai_case_record(c), include_unit=True) for i, c in enumerate(matched)]
            return header + "\n\n" + "\n".join(bullets), ""

        pool.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
        shown = pool[:show_limit]
        if not shown:
            return "No recorded maintenance cases were found in the Kurtex database.", ""
        excl_note = f" (excluding Unit {excluded_unit.upper()}, newest first)" if excluded_unit else " (newest first)"
        header = f"**Latest {len(shown)} fleet maintenance case{'s' if len(shown) != 1 else ''}**{excl_note}:"
        bullets = [_format_fast_case_bullet(i + 1, _ai_case_record(c), include_unit=True) for i, c in enumerate(shown)]
        return header + "\n\n" + "\n".join(bullets), ""



    def _read_ai_parts_manual(query):
        try:
            from backend.storage import postgres_parts_catalog
            return postgres_parts_catalog.search(query)
        except Exception:
            logger.warning("PostgreSQL parts catalog unavailable")
            return []

    def _ai_parts_matches(query,limit=8):
        terms=_maintenance_tokens(query)
        generic={"truck","trailer","unit","issue","problem","repair","service","check","maintenance","part","system"}
        terms={x for x in terms if x not in generic}
        ranked=[]
        for p in _read_ai_parts_manual(query):
            name=str(p.get("name") or ""); issues=" ".join(str(x) for x in (p.get("issues") or []))
            hay=" ".join([name,str(p.get("cat") or ""),str(p.get("keywords") or ""),issues,str(p.get("what") or ""),str(p.get("works") or "")]).lower()
            score=sum((5 if t in name.lower() else 3 if t in str(p.get("keywords") or "").lower() else 1) for t in terms if t in hay)
            if score: ranked.append((score,p))
        ranked.sort(key=lambda x:(-x[0],str(x[1].get("name") or "")))
        out=[]
        for score,p in ranked[:limit]:
            out.append({"id":p.get("id"),"name":p.get("name"),"category":p.get("cat"),"location":p.get("loc"),"keywords":p.get("keywords") or "","issues":p.get("issues") or [],
                        "checks":p.get("checks") or [],"guidance":p.get("fix") or "","source":p.get("source") or "","source_url":p.get("url") or ""})
        return out

    return (
        _HOWTO_DIAGNOSTIC_RE,
        _MOST_RECENT_FOLLOWUP_RE,
        _CASE_LIST_INTENT_RE,
        _extract_requested_case_count,
        _format_fast_case_bullet,
        _FAST_GREETING_RE,
        _ANALYTICS_DEEP_LLM_RE,
        _COST_THRESHOLD_RE,
        _try_fast_analytics_answer,
        _BOARD_SUMMARY_QUERY_RE,
        _strip_live_board_context,
        _try_fast_board_summary_answer,
        _ai_live_board_cases,
        _ai_board_answer,
        _try_fast_case_query_answer,
        _read_ai_parts_manual,
        _ai_parts_matches,
    )
