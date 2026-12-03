"""ai retrieval: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
import re
from backend.ai.maintenance_ai import tokens
from backend.ai.maintenance_ai import knowledge_excerpt
from flask import request


def register_ai_retrieval(*,
    learning_storage,
    fleet_knowledge_storage,
    is_testing,
    is_history_test_case,
    load_cases,
    _ai_case_record,
    _compute_ai_fleet_analytics,
    _ai_relevant_cases,
    _ai_knowledge_matches,
    _read_knowledge,
):
    def _ai_clip(value,limit):
        text=re.sub(r"\s+"," ",str(value or "")).strip()
        return text if len(text)<=limit else text[:max(0,limit-1)]+"…"

    _EXPLICIT_UNIT_RE = re.compile(
        r'\b(?:unit|truck|trailer|reefer|юнит|camion|remorc[aă])\s*#?\s*([a-z0-9-]{2,10})\b',
        re.I,
    )
    _NEGATED_UNIT_RE = re.compile(
        r'\b(?:not\s+(?:related\s+to|for|about|on|from)|other\s+than|besides|except(?:\s+for)?|excluding|without|outside(?:\s+of)?|not)\s+'
        r'(?:unit|truck|trailer|reefer|юнит|camion|remorc[aă])?\s*#?\s*([a-z0-9-]{2,10})\b',
        re.I,
    )
    _FLEET_SCOPE_RESET_RE = re.compile(
        r'\b(?:all\s+units|any\s+unit|other\s+units|across\s+(?:the\s+)?fleet|whole\s+fleet|general\s+cases|fleet\s+recent\s+cases|not\s+related\s+to\s+(?:it|this\s+unit|that\s+unit))\b',
        re.I,
    )
    _UNIT_PRONOUN_REF_RE = re.compile(
        r'\b(?:for\s+it|for\s+this|for\s+that|this\s+unit|that\s+unit|this\s+truck|this\s+trailer|its\b|'
        r'u\s+sure|are\s+you\s+sure|most\s+recent\s+one|latest\s+one|last\s+one|first\s+one)\b',
        re.I,
    )
    _GENERAL_FLEET_LIST_RE = re.compile(
        r'\b(?:current|latest|last|recent|open|active|closed)\s+(?:\d+\s+)?(?:recent\s+|latest\s+|open\s+|active\s+)?(?:cases?|records?|breakdowns?)\b|'
        r'\b\d+\s+(?:recent|latest|last|open|active|closed|current)\s+(?:cases?|records?|breakdowns?)\b|'
        r'\b(?:i\s+said|only|just)\s+(?:current|latest|last|recent|top)?\s*\d{1,2}\b',
        re.I,
    )
    _UNIT_STOP_WORDS = {
        "the", "for", "and", "not", "all", "any", "has", "had", "was", "are", "can", "his", "her", "its",
        "this", "that", "from", "with", "what", "when", "show", "find", "list", "last", "past", "open",
        "done", "case", "cases", "recent", "history", "issue", "issues", "repair", "repairs", "unit", "units",
    }


    def _extract_excluded_unit(text, known_units=None):
        """Detect negated unit references like 'not related to unit 308' or 'other than R376'."""
        raw = str(text or "")
        for m in _NEGATED_UNIT_RE.finditer(raw):
            cand = m.group(1).strip().lower()
            if cand and cand not in _UNIT_STOP_WORDS and any(c.isdigit() for c in cand):
                if not known_units or cand in known_units or re.search(r'\b(?:unit|truck|trailer|reefer)\b', m.group(0), re.I):
                    return cand
        return ""


    def _extract_unit_from_text(text, known_units=None):
        """Extract an explicit positive unit number from text, ignoring negated units ('not related to unit 308')."""
        raw = _NEGATED_UNIT_RE.sub(" ", str(text or ""))
        for m in _EXPLICIT_UNIT_RE.finditer(raw):
            cand = m.group(1).strip().lower()
            if cand and cand not in _UNIT_STOP_WORDS and any(c.isdigit() for c in cand):
                return cand
        if known_units:
            # Strip count numbers like '5 recent cases' or 'current 2' before scanning standalone tokens
            cleaned = re.sub(
                r'\b\d+\s+(?=(?:recent|latest|last|past|similar|open|closed|active|current|fleet|historical|history|top|more|new)?\s*(?:cases?|records?|issues?|reports?|days?|times?)\b)',
                ' ',
                raw,
                flags=re.I,
            )
            cleaned = re.sub(
                r'\b(?:current|latest|last|recent|top|only|just|said)\s+\d{1,2}\b',
                ' ',
                cleaned,
                flags=re.I,
            )
            for tok in re.findall(r'\b[a-z0-9-]{2,10}\b', cleaned.lower()):
                if tok in known_units and any(c.isdigit() for c in tok):
                    return tok
        return ""


    def _resolve_conversational_context(message, history, cases=None):
        """Resolve active unit number and symptom context across follow-up turns ('for it', 'this unit', '5 recent cases')."""
        all_cases = cases if cases is not None else [c for c in load_cases() if not is_testing(c)]
        known_units = {str(c.get("unit_number") or "").strip().lower() for c in all_cases if str(c.get("unit_number") or "").strip()}
        raw_msg = str(message or "")
        excluded_unit = _extract_excluded_unit(raw_msg, known_units)
        is_general_fleet_list = bool(_GENERAL_FLEET_LIST_RE.search(raw_msg) and not _UNIT_PRONOUN_REF_RE.search(raw_msg))
        scope_reset = bool(excluded_unit or _FLEET_SCOPE_RESET_RE.search(raw_msg) or is_general_fleet_list)
        active_unit = _extract_unit_from_text(raw_msg, known_units)
        if active_unit and excluded_unit and active_unit == excluded_unit:
            active_unit = ""
        carry_terms = []
        if not active_unit and not scope_reset and history:
            for turn in reversed(history[-6:]):
                t_content = str(turn.get("content") or "")
                if _extract_excluded_unit(t_content, known_units) or _FLEET_SCOPE_RESET_RE.search(t_content):
                    break
                found = _extract_unit_from_text(t_content, known_units)
                if found:
                    active_unit = found
                    break
        # Carry prior user symptom terms when the current turn is a short follow-up or pronoun query
        msg_tokens = tokens(message)
        if len(msg_tokens) <= 2 and not scope_reset and history:
            for turn in reversed(history[-6:]):
                if turn.get("role") == "user":
                    prev_t = str(turn.get("content") or "").strip()
                    if prev_t and prev_t.lower() != str(message or "").strip().lower():
                        carry_terms.append(prev_t[:240])
                        if len(carry_terms) >= 2:
                            break
        augmented = str(message or "").strip()
        if active_unit and active_unit.lower() not in augmented.lower():
            augmented = f"Unit {active_unit.upper()} {augmented}"
        if carry_terms:
            augmented = f"{augmented} {' '.join(carry_terms)}"
        return active_unit, augmented.strip()


    def _ai_context(query="",limit=6,include_cases=True,include_chat_history=True,active_unit="",excluded_unit="",include_analytics=False,board_cases=None):
        """Build a focused, high-signal context without flooding the prompt."""
        cases=board_cases if board_cases is not None else [c for c in load_cases() if not is_testing(c)]
        if not excluded_unit:
            known_units={str(c.get("unit_number") or "").strip().lower() for c in cases if str(c.get("unit_number") or "").strip()}
            excluded_unit=_extract_excluded_unit(query,known_units)
        if not active_unit and not excluded_unit:
            known_units={str(c.get("unit_number") or "").strip().lower() for c in cases if str(c.get("unit_number") or "").strip()}
            active_unit=_extract_unit_from_text(query,known_units)
        exact_unit_cases=[]
        if include_cases and active_unit:
            u_low=active_unit.strip().lower()
            unit_raw=[c for c in cases if str(c.get("unit_number") or "").strip().lower()==u_low]
            unit_raw.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
            for c in unit_raw:
                r=_ai_case_record(c)
                item={"unit":r["unit"],"type":r["type"],"driver":r["driver"],"group":r["group"],
                  "issue":_ai_clip(r["issue"],260),"description":_ai_clip(r["description"],340),
                  "notes":_ai_clip(r["notes"],300),"solved_by":r["solved_by"],
                  "resolution":_ai_clip(r["resolution"],480),"shop":r["shop"],"amount":r["amount"],
                  "priority":r["priority"],"status":r["status"],"opened":r["opened"],"closed":r["closed"]}
                exact_unit_cases.append({k:v for k,v in item.items() if v not in ("",None,[])})
        matched=_ai_relevant_cases(query,cases,min(limit,10)) if include_cases else []
        if include_cases and not matched and not active_unit:
            # Fallback to newest fleet cases when query is a general '5 recent cases' / 'not related to unit X' request
            ex_low = excluded_unit.strip().lower() if excluded_unit else ""
            pool_cases = [
                c for c in cases
                if not is_history_test_case(c)
                and (not ex_low or str(c.get("unit_number") or "").strip().lower() != ex_low)
            ]
            pool_cases.sort(key=lambda c: str(c.get("opened_at") or ""), reverse=True)
            matched = pool_cases[:max(limit, 8)]
        compact=list(exact_unit_cases[:10])
        seen_keys={(x.get("unit",""),x.get("issue",""),x.get("driver",""),x.get("opened","")) for x in compact}
        ex_low = excluded_unit.strip().lower() if excluded_unit else ""
        for c in matched:
            if ex_low and str(c.get("unit_number") or "").strip().lower() == ex_low:
                continue
            r=_ai_case_record(c)
            item={"unit":r["unit"],"type":r["type"],"driver":r["driver"],"group":r["group"],
              "issue":_ai_clip(r["issue"],260),"description":_ai_clip(r["description"],340),
              "notes":_ai_clip(r["notes"],300),"solved_by":r["solved_by"],
              "resolution":_ai_clip(r["resolution"],480),"shop":r["shop"],"amount":r["amount"],
              "priority":r["priority"],"status":r["status"],"opened":r["opened"],"closed":r["closed"]}
            cleaned_item={k:v for k,v in item.items() if v not in ("",None,[])}
            k=(cleaned_item.get("unit",""),cleaned_item.get("issue",""),cleaned_item.get("driver",""),cleaned_item.get("opened",""))
            if k not in seen_keys:
                seen_keys.add(k)
                compact.append(cleaned_item)
            if len(compact)>=max(limit,10):
                break
        notes=[]
        if True:
            raw=_read_knowledge() or []
            q_toks=tokens(query)
            if q_toks:
                for n in raw[-40:]:
                    n_txt = json.dumps(n, ensure_ascii=False).lower() if isinstance(n, dict) else str(n).lower()
                    if any(w in n_txt for w in q_toks):
                        if isinstance(n,dict):
                            notes.append({k:_ai_clip(n.get(k),360) for k in ("part","note","author","updated") if n.get(k)})
                        else:
                            notes.append(_ai_clip(n,360))
                        if len(notes)>=3:
                            break
        approved=[]
        for x in _ai_knowledge_matches(query,3):
            approved.append({"id":x.get("id"),"title":_ai_clip(x.get("title"),120),
              "tags":(x.get("tags") or [])[:6],"content":knowledge_excerpt(x.get("content"),query,1000)})
        lessons=learning_storage().matches(query,limit=3) if include_cases and board_cases is None else []
        fleet_exp=fleet_knowledge_storage().matches(query,4) if (include_cases and len(compact)<4 and board_cases is None) else []
        if include_cases and active_unit and not exact_unit_cases:
            u_low=active_unit.strip().lower()
            for fx in fleet_exp:
                if isinstance(fx,dict) and str(fx.get("unit_number") or fx.get("unit") or "").strip().lower()==u_low:
                    fx_item={
                        "unit":str(fx.get("unit_number") or fx.get("unit") or active_unit.upper()),
                        "driver":fx.get("report_driver") or fx.get("driver_name") or "",
                        "group":fx.get("group_name") or "",
                        "issue":_ai_clip(fx.get("issue_text") or fx.get("description") or "",260),
                        "resolution":_ai_clip(fx.get("resolution") or fx.get("solution") or fx.get("close_notes") or "",300),
                        "status":fx.get("status") or "",
                    }
                    fx_clean={k:v for k,v in fx_item.items() if v not in ("",None,[])}
                    exact_unit_cases.append(fx_clean)
                    if fx_clean not in compact:
                        compact.insert(0,fx_clean)
        out={"retrieval":{"historical_cases_total":len(cases),"cases_in_prompt":len(compact),"approved_items_in_prompt":len(approved),"historical_chats_in_prompt":0}}
        if include_analytics and cases:
            out["fleet_analytics"] = _compute_ai_fleet_analytics(cases)
        if active_unit and include_cases:
            out["exact_unit_lookup"]={"unit":active_unit.upper(),"total_recorded":len(exact_unit_cases),"cases":exact_unit_cases[:12]}
        if excluded_unit:
            out["excluded_unit"]=excluded_unit.upper()
        if compact: out["cases"]=compact
        if notes: out["knowledge_notes"]=notes
        if approved: out["approved_maintenance_knowledge"]=approved
        if lessons: out["reviewed_lessons"]=lessons
        if fleet_exp: out["fleet_experience"]=fleet_exp
        return out

    return (
        _ai_clip,
        _EXPLICIT_UNIT_RE,
        _NEGATED_UNIT_RE,
        _FLEET_SCOPE_RESET_RE,
        _UNIT_PRONOUN_REF_RE,
        _GENERAL_FLEET_LIST_RE,
        _UNIT_STOP_WORDS,
        _extract_excluded_unit,
        _extract_unit_from_text,
        _resolve_conversational_context,
        _ai_context,
    )
