"""Kurtex AI: answers that come straight from the cases, without a language model."""
import re
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

from backend.ai import case_answers, case_search, fault_codes, report_cards
from backend.ai.ai_intent import classify_task, greeting_language, small_reply
from backend.ai.chat_text import (
    _parse_case_amount_usd, _ai_clip, _ai_is_open, _ANALYTICS_DEEP_LLM_RE, _COST_THRESHOLD_RE,
    _BOARD_SUMMARY_QUERY_RE, _is_today_summary, _BOARD_ITSELF_RE, _ai_money_question, _ACTION_PERIOD_RE,
    _ai_own_attachments, _PICTURE_WORDS, _maintenance_tokens,
)
from backend.core.agent_identity import matches_agent
from backend.core.app_time import chicago_now
from backend.core.case_presentation import case_local_date
from backend.core.chat_presentation import strip_live_board_context as _strip_live_board_context
from backend.core.test_case_rules import is_history_test_case, is_test_group_name, is_testing


def build(context, *, resolve_category, parts_reference, case_access):
    """context: the result of ai_chat_context.build."""
    _ai_case_record = context._ai_case_record
    _compute_ai_fleet_analytics = context._compute_ai_fleet_analytics
    _visible_cases = context._visible_cases
    _ai_cases = context._ai_cases
    _ai_plan = context._ai_plan
    
    def _try_fast_analytics_answer(raw_msg, all_cases, language="en"):
        """(text, card) with exact numbers for breakdown counts and price limits."""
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

        thresh_match = _COST_THRESHOLD_RE.search(q_low)

        # 1. Specific dollar threshold ("under $500", "under 500", "over $500", "over 500", etc.)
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
                ), None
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
            return "\n".join(lines), report_cards.priced(shown, len(matches), tier_total, tier_label, scope_lbl)

        # 2. Top broken trucks / trailers / reefers / repeat units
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
            return f"No recorded breakdown frequency data found across **{analytics['total_cases']}** Kurtex cases.", None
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
        return "\n".join(lines), report_cards.breakdowns(shown, language, label)

    def _board_summary_pool(q, all_cases):
        """(today or '', the cases a board summary covers)."""
        active_statuses = {"open", "assigned", "reported", "missed"}
        done_statuses = {"done", "resolved", "closed"}
        today = chicago_now().date().isoformat() if _is_today_summary(q) else ""

        def _on_summary(c):
            status = str(c.get("status") or "").strip().lower()
            if today:
                return status in active_statuses | done_statuses and case_local_date(c) == today
            return status in active_statuses and not c.get("board_hidden")

        pool = [
            _ai_case_record(c)
            for c in (all_cases or [])
            if isinstance(c, dict)
            and not is_testing(c)
            and not is_history_test_case(c)
            and not is_test_group_name(c.get("group_name") or c.get("group") or "")
            and _on_summary(c)
        ]
        return today, pool

    def _board_summary_card(q, all_cases, language):
        today, pool = _board_summary_pool(q, all_cases)
        return report_cards.board(pool, bool(today), language) if pool else None

    def _try_fast_board_summary_answer(raw_msg, all_cases):
        """Build a crisp, grouped Markdown Live Board summary (headings + single-line bullets, zero inline blobs)."""
        q = _strip_live_board_context(raw_msg)
        if not q or not _BOARD_SUMMARY_QUERY_RE.match(q):
            return None, None
        today, pool = _board_summary_pool(q, all_cases)
        if today and not pool:
            return ("**Board Summary for Today** — no cases were opened today yet.\n\n"
                    "Ask for the **active board summary** to see everything that is still open."), ""
        if not pool:
            return None, None

        done = [r for r in pool if r["status"].strip().lower() in ("done", "resolved", "closed")]
        pool_all, pool = pool, [r for r in pool if r not in done]
        high = [r for r in pool if r["priority"] == "high"]
        med = [r for r in pool if r["priority"] == "medium"]
        low = [r for r in pool if r["priority"] not in ("high", "medium")]
        in_shop = [r for r in pool if r["board_stage"] == "dealer_shop" or bool(r["shop"])]
        unassigned = [r for r in pool if not r["agent"] and not r["board_stage"]]
        priced = [(_parse_case_amount_usd(r["amount"]), r) for r in pool_all]
        priced = [(amt, r) for amt, r in priced if amt is not None]
        total_spend = sum(amt for amt, _ in priced)

        kpi_bits = [f"**{len(pool_all)} opened**", f"**{len(done)} done**", f"**{len(pool)} still open**"] if today else [
            f"**{len(pool)} active cases**",
            f"**{len(high)} High**",
            f"**{len(med)} Medium**",
            f"**{len(low)} Low**",
            f"**{len(in_shop)} in Shop**",
            f"**{len(unassigned)} Unassigned**",
        ]
        if total_spend > 0:
            kpi_bits.append(f"**${total_spend:,.2f}** logged")
        title = f"Board Summary for Today ({chicago_now().strftime('%b')} {chicago_now().day})" if today else "Active Board Summary"
        lines = [f"**{title}** — " + " · ".join(kpi_bits)]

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

        if today:
            shown = {id(r) for r in high[:8] + shop_non_high[:6] + med_rest[:5]}
            rest = [r for r in pool if id(r) not in shown and r not in high and r not in shop_non_high and r not in med_rest]
            for label, group in (("Other Open Cases", rest), ("Done", done)):
                if group:
                    lines.append(f"\n### {label} ({len(group)})")
                    lines += [_fmt_unit_bullet(r) for r in group[:10]]
                    if len(group) > 10:
                        lines.append(f"- *…plus {len(group) - 10} more.*")
            return "\n".join(lines), ""

        stage_groups = Counter((r["board_stage"] or ("assigned" if r["agent"] else "unassigned")) for r in pool)
        lines.append("\n### Queue Breakdown")
        for st_key, cnt in stage_groups.most_common():
            st_lbl = "Assigned Agent Queue" if st_key == "assigned" else ("Unassigned" if st_key == "unassigned" else st_key.replace("_", " ").title())
            sample_units = [f"Unit {r['unit']}" for r in pool if (r["board_stage"] or ("assigned" if r["agent"] else "unassigned")) == st_key and r["unit"]][:4]
            sample_txt = f" ({', '.join(sample_units)}{', …' if cnt > 4 else ''})" if sample_units else ""
            lines.append(f"- **{st_lbl}:** **{cnt}**{sample_txt}")

        return "\n".join(lines), ""

    def _ai_expense_card(message, plan, language, period=None, kind=""):
        """(text, card) with what the repairs cost, from the same report as the Fleet Expenses page."""
        from backend.ai.fleet_expenses import recording_since, report
        everything = [c for c in _visible_cases() if isinstance(c, dict)]
        today = chicago_now().date()
        start, end, when, days = period or report_cards.span(message, plan, today)
        cases = everything
        if plan["units"] or plan["topics"] or plan["exclude"]:
            only = {**plan, "words": [], "status": "", "since": "", "until": "", "mine": False, "vehicle": ""}
            cases = case_search.find(only, everything, _ai_is_open, case_local_date)
        filters = {"type": kind or plan["vehicle"]} if kind or plan["vehicle"] else {}
        since = recording_since(everything, case_local_date)
        def build(first, last):
            x = report(cases, case_local_date, first, last, resolve_category, filters)
            x["recording_since"] = since  # a unit's first repair is not the day the recording started
            if x["previous"]:
                x["previous"]["comparable"] = bool(since and x["previous"]["start"] >= since)
            return x
        current = build(start, end)
        week = build((today - timedelta(days=6)).isoformat(), today.isoformat()) if end == today.isoformat() else None
        about = " · ".join(filter(None, [", ".join("Unit " + u.upper() for u in plan["units"][:3]), ", ".join(case_search.topic_name(t, language) for t in plan["topics"][:2]), (kind or plan["vehicle"] or "").capitalize()]))
        return report_cards.expenses(current, week, language, when, days, message, about)

    def _try_fast_case_query_answer(message, history, language="en", user=None):
        """(text, card) for expenses, lists, counts, board summaries and handovers, written by code from the cases. (None, None) when the question needs thinking."""
        raw = str(message or "").strip()
        if not raw or not case_access():
            return None, None
        q_only = _strip_live_board_context(raw)
        if _BOARD_SUMMARY_QUERY_RE.match(q_only):
            all_cases = [c for c in _visible_cases() if not is_testing(c)]
            ans_b, _ = _try_fast_board_summary_answer(raw, all_cases)
            if ans_b:
                return ans_b, _board_summary_card(q_only, all_cases, language)
        all_cases = _ai_cases()
        plan = _ai_plan(raw, history, all_cases, ask_model=False)
        money = _ai_money_question(q_only, history, plan)
        if money and not report_cards.needs_advice(money):
            return _ai_expense_card(q_only if money == q_only else q_only + " " + money, plan, language)
        if any(k in q_only.lower() for k in ("broke", "500", "under ", "over ", "below ", "above ", "repeat", "top truck", "top unit", "top trailer", "top reefer", "analytics")):
            ans_a, card_a = _try_fast_analytics_answer(raw, [c for c in _visible_cases() if not is_testing(c)], language)
            if ans_a:
                return ans_a, card_a
        if "[live board summary]" in raw.lower() and (_BOARD_ITSELF_RE.search(q_only) or not (plan["units"] or plan["topics"] or plan["status"] or plan["since"] or plan["count"] or plan["newest"] or plan.get("handover"))):
            return None, None
        if plan["unknown"]:
            plan = _ai_plan(raw, history, all_cases)
        if plan["kind"] not in ("list", "count"):
            return None, None
        pool = all_cases if plan["units"] else [c for c in all_cases if str(c.get("unit_number") or "").strip()]
        me = lambda c: matches_agent(c, user or {})
        records = [_ai_case_record(c) for c in case_search.find(plan, pool, _ai_is_open, case_local_date, me)]
        unit = (plan["units"] or [""])[0]
        unit_total = fleet_total = open_total = 0
        if not records and unit:
            unit_total = sum(str(c.get("unit_number") or "").strip().lower() in plan["units"] for c in pool)
            if plan["topics"] or plan["words"]:
                fleet_total = len(case_search.find({**plan, "units": []}, pool, _ai_is_open, case_local_date, me))
        if plan.get("handover") and not records:
            open_total = sum(map(_ai_is_open, pool))
        answer = case_answers.answer(plan, records, language, unit_total, fleet_total, open_total)
        return answer, report_cards.cases(answer, records, plan, language)

    def _ai_expense_action(message, action_context, language):
        """The "Ask AI" button of Fleet Expenses: the period and equipment on that page, counted again here."""
        if not case_access():
            return None, None
        period = _ACTION_PERIOD_RE.search(action_context)
        if '"fleet_expense_analysis"' not in action_context or not period:
            return None, None
        start = period[1] if period[1] != "null" else ""
        kind = re.search(r'"filters":\{[^}]*"type":"(\w+)"', action_context)
        plan = case_search.understand("", (), (), chicago_now().date())
        return _ai_expense_card(message, plan, language, (start, period[2], "range" if start else "all", ""), kind[1] if kind else "")

    def _ai_parts_matches(query,limit=8):
        terms=_maintenance_tokens(query)
        generic={"truck","trailer","unit","issue","problem","repair","service","check","maintenance","part","system"}
        terms={x for x in terms if x not in generic}
        ranked=[]
        for p in parts_reference():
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

    def _ai_media_for_followup(message,history):
        """The last picture, when this message can be about it. A question that stands on its own gets none."""
        asked=[m for m in _ai_own_attachments(history) if m.get("role")=="user"][-3:]
        ids=next((m["attachment_ids"] for m in reversed(asked) if m.get("attachment_ids")),[])
        if not ids or _PICTURE_WORDS.search(message):return ids
        if greeting_language(message) or small_reply(message) or fault_codes.mentioned(message) or _BOARD_SUMMARY_QUERY_RE.match(message):return []
        plan=case_search.understand(message,(),_ai_cases(),chicago_now().date())
        about_cases=re.search(r"\bcase\w*\b|\bcaz\w*\b|\bcaso\w*\b|кейс|случа",message,re.I)
        return [] if plan["units"] or (about_cases and plan["kind"] in ("list","count")) else ids

    return SimpleNamespace(
        _try_fast_analytics_answer=_try_fast_analytics_answer, _board_summary_pool=_board_summary_pool,
        _board_summary_card=_board_summary_card, _try_fast_board_summary_answer=_try_fast_board_summary_answer,
        _ai_expense_card=_ai_expense_card, _try_fast_case_query_answer=_try_fast_case_query_answer,
        _ai_expense_action=_ai_expense_action, _ai_parts_matches=_ai_parts_matches,
        _ai_media_for_followup=_ai_media_for_followup)
