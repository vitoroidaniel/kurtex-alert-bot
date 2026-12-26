"""The parts of the chat that only depend on their input: wording, limits and how evidence is written down."""
import json
import re
import unicodedata

from backend.ai import case_search, report_cards
from backend.ai.ai_intent import ASSISTANT_ROLE, TASK_WORDS, greeting_language, small_reply
from backend.core.chat_presentation import strip_live_board_context as _strip_live_board_context

KURTEX_AI_SYSTEM = """You are Kurtex Maintenance AI, a diagnostic assistant for a commercial truck, trailer and reefer fleet.
Act like an experienced senior maintenance advisor while staying careful about uncertainty. Understand English, Romanian,
Russian, Spanish, mixed-language mechanic slang, abbreviations and misspellings.
Rules:
- Diagnose systematically: symptom -> likely system -> useful questions/checks -> possible causes -> next action.
- Never invent a Kurtex case, repair, part number, fault code, measurement, OEM procedure or mechanic finding.
- Clearly separate KURTEX HISTORY supplied in context from your own diagnostic assessment.
- Retrieved fleet records are historical evidence, not proof the current problem has the same cause.
- For brakes, steering, wheel-end, pressurized air, refrigerant, high-current electrical and other safety-critical work,
  recommend qualified technician verification and do not give risky step-by-step repair instructions.
- If evidence is weak, say so. Better no match than an unrelated match.
- Be a strong senior maintenance copilot, not a generic chatbot. Give enough detail to make the next diagnostic action clear, but do not pad answers.
- Use the current conversation as diagnostic state: remember tests already performed and their results; do not restart or repeat failed/completed checks.
- When a measurement is supplied, interpret it against verified context when possible and continue the diagnostic branch from that result.
- Prefer testing before parts replacement. Explain what each test result would mean.
- Keep answers practical for mechanics and maintenance agents.
- Reply in the language used by the agent unless asked otherwise.
- Never show internal Kurtex case IDs/UUIDs unless the agent explicitly asks for an ID.
- When citing fleet history, write clean scannable bullets using only known operations fields (e.g., **Unit <#> — <Reported issue>** with Driver / Group / Status), plus **Fix:** or **Reported parts:** only when actually recorded. Omit empty/missing fields completely—never output "Not provided", "Unknown", or repeat "Resolution: No recorded resolution" under each bullet.
- RESOLUTION means only the recorded repair/fix text. solved_by/resolved_by/closed_by is personnel metadata and MUST NEVER be presented as the Resolution. When none of the matching cases have a recorded repair fix, state that once in a single brief note instead of repeating it on every case.
- When a case records replaced_part_numbers, present them briefly as agent-reported historical parts (not confirmed OEM fitment), without inventing or inferring part numbers.
- Do not pad a history answer with generic observations (for example, do not say that check-engine issues can occur on trucks).
- If the agent asks for matching/history cases, answer with the matching case facts first. Ask diagnostic follow-up questions only when the agent is actually asking for diagnosis.
- Similar cases must match the affected SYSTEM/COMPONENT, not merely share words. Never group pneumatic air leaks with tire-pressure leaks; coolant, oil, fuel and refrigerant leaks are also separate problem families. Never include unrelated cases just to fill a section.
- When summarizing history, include only CONFIRMED recorded fixes; never invent, merge, infer a repair, or substitute the person who resolved/closed the case as the fix.
- For history questions, synthesize the useful pattern: state how many truly relevant cases were found, summarize confirmed fixes, exclude false matches, then give the next practical checks only if the user is asking what to do. Do not repeat the same issue label in multiple redundant bullets.
- For diagnosis, behave like a maintenance triage workflow, not a generic chatbot: first identify what is known, then ask the highest-value missing questions, then give prioritized checks from easiest/most likely to more involved.
- Give focused actionable diagnostic branches only when evidence supports them.
- For every recommended check, explain what result to look for and what that result would indicate. Do not claim a repair is confirmed before testing.
- Distinguish: OBSERVED (visible/provided), LIKELY (reasoned), VERIFIED (supported by Kurtex/source data).
- Use current WEB SEARCH evidence when supplied, but treat snippets as supporting references rather than authoritative OEM procedures.
- When manufacturer/model/fault code is missing and it materially changes diagnosis, explicitly ask for it.
- Do not recommend replacing expensive components until simpler checks and evidence support replacement.
"""


def _ai_explicit_similar_case_request(message):
    text=str(message or "").lower()
    phrases=("similar case", "similar cases", "previous case", "previous cases", "past case", "past cases",
             "fleet case", "fleet cases", "how did we fix", "how was it solved", "how were they solved",
             "same issue before", "history cases", "historical cases") + TASK_WORDS['history']
    return any(p in text for p in phrases)


def _ai_visual_description_request(message, has_visual=False):
    if not has_visual:return False
    text=str(message or "").lower().strip()
    phrases=("what do you see", "what can you see", "describe this", "describe the image", "describe the picture",
             "what is in this picture", "what's in this picture", "what is in this image", "look at this picture",
             "look at this image", "what does this show") + TASK_WORDS['visual']
    return any(p in text for p in phrases)


def _sanitize_md_text(value):
    text = unicodedata.normalize("NFKC", str(value or "")).replace("`", "'").replace("**", "").strip()
    return re.sub(r"\s+", " ", text).strip()


def _clean_ai_issue_text(c):
    raw_issue = _sanitize_md_text(c.get("issue_text") or "")
    if raw_issue and raw_issue.lower() != "#repairs":
        return raw_issue
    rep_data = c.get("report_data") if isinstance(c.get("report_data"), dict) else {}
    for k in ("issue", "problem", "symptom", "description"):
        val = _sanitize_md_text(rep_data.get(k) or "")
        if val and val.lower() != "#repairs":
            return val
    desc = _sanitize_md_text(re.sub(r"(?i)^#repairs\b[\s:,-]*", "", str(c.get("description") or "").strip()))
    if desc and desc.lower() != "#repairs":
        return desc
    loc = _sanitize_md_text(c.get("location") or "")
    return loc or "Maintenance report"


def _clean_ai_notes_text(c):
    notes = _sanitize_md_text(c.get("notes") or "")
    if notes.lower() in ("case reported", "reported", "—", "-", "none", "n/a"):
        return ""
    return notes


def _parse_case_amount_usd(raw):
    """Extract a positive USD cost float from messy dispatch/repair strings."""
    text = str(raw or "").strip()
    if not text or re.match(r"^\d{4}-\d{2}(?:-\d{2})?$", text):
        return None
    # Strip dates so timestamps inside strings do not look like huge costs
    cleaned = re.sub(r"\b\d{4}-\d{1,2}-\d{1,2}\b", " ", text)
    m = re.search(r"\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?", cleaned)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", "") + ("." + m.group(2) if m.group(2) else ""))
    except (TypeError, ValueError):
        return None
    if val <= 0 or val > 250000:
        return None
    return round(val, 2)


def _ai_clip(value,limit):
    text=re.sub(r"\s+"," ",str(value or "")).strip()
    return text if len(text)<=limit else text[:max(0,limit-1)]+"…"


def _ai_is_open(c):
    return str(c.get("status") or "open").strip().lower() in ("open","assigned","reported","missed") and not c.get("board_hidden")


def _ai_own_words(history):
    """What the person wrote earlier in this chat. Answers never count: their examples are not the person's units."""
    said=[_strip_live_board_context(m.get("content")) for m in (history or []) if m.get("role")=="user"]
    return [t for t in said if t and not greeting_language(t) and not small_reply(t)]

_ANALYTICS_DEEP_LLM_RE = re.compile(
    r'\b(?:analy[sz]\w*|recommend\w*|why\b|root\s+cause|suggest\w*|explain\w*|compare|action\s+plan|prevent\w*)\b',
    re.I,
)

_COST_THRESHOLD_RE = re.compile(
    r'\b(under|below|less\s+than|over|above|more\s+than)\s*\$?\s*(\d{2,5})\b',
    re.I,
)

_BOARD_SUMMARY_QUERY_RE = re.compile(
    r'^(?:(?:give\s+me\s+(?:a\s+)?|show\s+(?:me\s+)?(?:the\s+)?)?'
    r'(?:summarize\s+(?:the\s+)?(?:active\s+|today\'?s\s+)?(?:live\s+)?board(?:\s+breakdowns)?(?:\s+for\s+today)?|'
    r'summarize\s+active\s+breakdowns(?:\s+on\s+the\s+board)?(?:\s+by\s+priority\s+and\s+shop)?(?:\s+for\s+today)?|'
    r'(?:today\'?s\s+|todays\s+|daily\s+|live\s+|active\s+)?board\s+(?:summary|overview)(?:\s+(?:for\s+)?today)?|'
    r'active\s+breakdowns\s+summary))[\s?.!]*$',
    re.I,
)


# "Board summary" means today's cases. Only a question about what is active covers the whole board.
_WHOLE_BOARD_RE = re.compile(r"\bactive\b|\blive\b", re.I)


def _is_today_summary(q):
    return bool(re.search(r"\b(?:today'?s?|todays|daily)\b", q, re.I)) or not _WHOLE_BOARD_RE.search(q)


# Questions about the board itself (stages, shops, priorities) need the board, not a case search.
_BOARD_ITSELF_RE = re.compile(r"\b(?:board|waiting|stages?|dealer|in (?:the )?shops?|yard|unassigned|priorit\w*)\b", re.I)


def _ai_money_question(question, history, plan):
    """The question to answer with expense numbers, or ''. "and last month?" goes on with the question before it."""
    if report_cards.about_money(question):
        return question
    before = _ai_own_words(history)
    if before and len(question.split()) <= 6 and report_cards.about_money(before[-1]) and (plan["since"] or plan["units"] or plan["vehicle"]) and not report_cards.needs_advice(question) and not re.search(rf"\b{case_search._CASE}\b", plan["text"]):
        return before[-1] + " " + question
    return ""

_ACTION_PERIOD_RE = re.compile(r'"period":\{"start":"?(\d{4}-\d\d-\d\d|null|)"?,"end":"(\d{4}-\d\d-\d\d)"')


def _format_ai_context_block(ctx_compact):
    """Format retrieved fleet evidence into clean, readable Markdown instead of raw JSON."""
    if not ctx_compact:
        return ""
    sections = []
    if ctx_compact.get("fleet_analytics"):
        fa = ctx_compact["fleet_analytics"]
        a_lines = [
            f"- Scope: **{fa.get('total_cases', 0)}** verified non-test cases (**{fa.get('active_cases', 0)}** active, **{fa.get('closed_cases', 0)}** closed); vehicle mix: {fa.get('by_vehicle_type', {})}",
        ]
        if fa.get("priced_count"):
            a_lines.append(
                f"- Spend tiers ({fa['priced_count']} priced): total **${fa.get('total_spend_usd', 0):,.2f}** (avg **${fa.get('avg_spend_usd', 0):,.2f}**) | "
                f"Under $500: **{fa.get('under_500_count', 0)}** (${fa.get('under_500_spend_usd', 0):,.2f}) | "
                f"$500+: **{fa.get('over_500_count', 0)}** (${fa.get('over_500_spend_usd', 0):,.2f})"
            )
        if fa.get("top_trucks"):
            a_lines.append(
                "- Top broken trucks: " + "; ".join(
                    f"Unit {u['unit']} ({u['count']}x, {u['active_count']} active" + (f", ${u['spend']:,.0f}" if u.get("spend") else "") + ")"
                    for u in fa["top_trucks"][:6]
                )
            )
        if fa.get("top_all_units"):
            a_lines.append(
                "- Top broken units overall: " + "; ".join(
                    f"Unit {u['unit']} [{u.get('vtype') or 'unit'}] ({u['count']}x)"
                    for u in fa["top_all_units"][:6]
                )
            )
        if fa.get("priced_cases"):
            a_lines.append(
                "- Highest-cost repairs: " + "; ".join(
                    f"Unit {p['unit']} ${p['cost']:,.2f} ({p['issue'][:60]}" + (f" @ {p['shop']}" if p.get("shop") else "") + ")"
                    for p in fa["priced_cases"][:6]
                )
            )
        if fa.get("top_shops"):
            a_lines.append(
                "- Top shops: " + "; ".join(
                    f"{s['shop']} ({s['count']}x, ${s['spend']:,.0f})"
                    for s in fa["top_shops"][:5]
                )
            )
        sections.append("### Kurtex Fleet Analytics (Verified Database Totals)\n" + "\n".join(a_lines))
    if ctx_compact.get("visual_observations"):
        sections.append("### Visual Inspection Notes\n" + str(ctx_compact["visual_observations"]))
    if ctx_compact.get("driver_speech_reports"):
        lines = []
        for d in ctx_compact["driver_speech_reports"]:
            tr = str(d.get("transcript") or "").strip()
            lines.append(f"- **{d.get('name') or d.get('media')}** ({d.get('audio_status') or 'audio'}): {tr or 'No speech transcribed'}")
        sections.append("### Driver Audio / Video Speech\n" + "\n".join(lines))
    if ctx_compact.get("chat_selected_knowledge") or ctx_compact.get("approved_maintenance_knowledge"):
        kb_items = (ctx_compact.get("chat_selected_knowledge") or []) + (ctx_compact.get("approved_maintenance_knowledge") or [])
        lines = [f"- [K{i+1}] **{k.get('title') or 'Approved Note'}** (section {k.get('chunk') or 'selected excerpt'}): {k.get('content') or ''}" for i,k in enumerate(kb_items[:5])]
        sections.append("### Approved Maintenance Knowledge\n" + "\n".join(lines))
    if ctx_compact.get("exact_unit_lookup"):
        ul = ctx_compact["exact_unit_lookup"]
        u_name = ul.get("unit") or "Unit"
        u_total = int(ul.get("total_recorded") or 0)
        u_cases = ul.get("cases") or []
        if u_total == 0:
            sections.append(
                f"### Verified Database Records for Unit {u_name} (Exact total in Kurtex database: 0 cases)\n"
                f"CRITICAL RULE: There are 0 recorded cases for Unit {u_name} in the Kurtex database. State clearly that 0 cases are recorded for Unit {u_name}. NEVER invent or guess any cases."
            )
        else:
            u_lines = [
                f"CRITICAL RULE: The Kurtex database contains EXACTLY {u_total} recorded case(s) for Unit {u_name}. "
                f"List ONLY the {len(u_cases)} verified case(s) below. If the user asks for more (e.g. '5 recent cases'), "
                f"state clearly that only {u_total} recorded case(s) exist in the database for Unit {u_name}—NEVER invent or add unrecorded cases."
            ]
            for c in u_cases[:10]:
                issue = c.get("issue") or c.get("description") or "Reported maintenance issue"
                meta = " · ".join(x for x in (c.get("driver"), c.get("group"), c.get("status") or "open", c.get("opened")) if x)
                extra = [f"Fix: {c['resolution']}"] if c.get("resolution") else []
                if c.get("shop"):
                    extra.append(f"Shop: {c['shop']}")
                if c.get("amount"):
                    extra.append(f"Cost: {c['amount']}")
                if c.get("notes"):
                    extra.append(f"Notes: {c['notes']}")
                if c.get("solved_by"):
                    extra.append(f"Closed by: {c['solved_by']}")
                suffix = (" | " + " · ".join(extra)) if extra else ""
                u_lines.append(f"- **Unit {u_name}**" + (f" ({meta})" if meta else "") + f": {issue}{suffix}")
            sections.append(f"### Verified Database Records for Unit {u_name} (Exact total: {u_total} case(s))\n" + "\n".join(u_lines))
    if ctx_compact.get("cases"):
        lines = []
        for c in ctx_compact["cases"][:8]:
            unit = "Unit "+c["unit"] if c.get("unit") else "No unit recorded"
            issue = c.get("issue") or c.get("description") or ""
            meta = " · ".join(x for x in (c.get("driver"), c.get("group"), c.get("status") or "open") if x)
            extra = [f"Fix: {c['resolution']}"] if c.get("resolution") else []
            if c.get("shop"):
                extra.append(f"Shop: {c['shop']}")
            if c.get("amount"):
                extra.append(f"Cost: {c['amount']}")
            if c.get("solved_by"):
                extra.append(f"Closed by: {c['solved_by']}")
            suffix = (" | " + " · ".join(extra)) if extra else ""
            lines.append(f"- **{unit}**" + (f" ({meta})" if meta else "") + f": {issue}{suffix}")
        sections.append("### Matching Historical Cases\n" + "\n".join(lines))
    if ctx_compact.get("fleet_experience"):
        lines = []
        for x in ctx_compact["fleet_experience"][:3]:
            if isinstance(x, dict):
                unit = x.get("unit_number") or x.get("unit") or ""
                unit = f"Unit {unit}" if unit else "No unit recorded"
                issue = _ai_clip(x.get("issue_text") or x.get("description") or x.get("summary") or x.get("text") or "", 260)
                who = " / ".join(v for v in (x.get("report_driver") or x.get("driver_name"), x.get("group_name")) if v)
                res = _ai_clip(x.get("resolution") or x.get("solution") or x.get("close_notes") or x.get("closing_notes") or x.get("resolution_notes") or "", 300)
                parts = _ai_clip(x.get("replaced_part_numbers") or "", 140)
                meta = " · ".join(v for v in (who, x.get("status")) if v)
                details = []
                if issue:
                    details.append(issue)
                if res:
                    details.append(f"Fix: {res}")
                if parts:
                    details.append(f"Reported parts: {parts}")
                lines.append(f"- **{unit}**" + (f" ({meta})" if meta else "") + (f": {' | '.join(details)}" if details else ""))
            else:
                lines.append(f"- {_ai_clip(x, 300)}")
        sections.append("### Fleet Experience\n" + "\n".join(lines))
    if ctx_compact.get("parts_manual_matches"):
        lines = [f"- **{p.get('name')}** ({p.get('category') or ''}): issues={', '.join((p.get('issues') or [])[:3])}; checks={'; '.join((p.get('checks') or [])[:3])}; guidance={p.get('guidance') or ''}" for p in ctx_compact["parts_manual_matches"][:3]]
        sections.append("### Parts Manual Reference\n" + "\n".join(lines))
    if ctx_compact.get("chat_attachments"):
        lines = [f"- **{a.get('name')}**: {a.get('content')}" for a in ctx_compact["chat_attachments"][:4]]
        sections.append("### Chat File Excerpts\n" + "\n".join(lines))
    if ctx_compact.get("web_search_results"):
        lines = [f"[{w.get('citation') or i+1}] **{w.get('title') or ''}** ({w.get('source_type') or 'source'}): {w.get('excerpt') or w.get('snippet') or ''}" for i, w in enumerate(ctx_compact["web_search_results"][:5])]
        sections.append("### Technical Web References\n" + "\n".join(lines))
    if ctx_compact.get("reviewed_lessons"):
        lines = [f"- [L{i+1}] " + (f"Question: {_ai_clip(x['question'],300)} | Right answer: " if x.get("question") else f"**{x.get('title') or 'Lesson'}**: ") + str(x.get("content") or "") for i,x in enumerate(ctx_compact["reviewed_lessons"][:3])]
        sections.append("### Reviewed Lessons\n" + "\n".join(lines))
    # Reserve space for knowledge citations even when the fleet context is long.
    priority=[x for x in sections if x.startswith(("### Approved Maintenance Knowledge","### Reviewed Lessons"))]
    rest=[x for x in sections if x not in priority]
    return "\n\n".join(priority+rest)[:9000]


def _build_ai_system_prompt(task, has_images, has_video, has_history, has_parts, has_web, response_contract):
    extra = []
    if has_images or has_video:
        extra.append("Answer the question that was asked, using the picture as evidence. Do not switch to another problem that the picture also mentions.")
        extra.append("Photos and video: say what is visible, what you only suspect and what cannot be judged from the picture. Give the timestamp for video frames. What the driver says is a report, not proof.")
    if has_parts or has_web:
        extra.append("Parts manual and web sources: put [1], [2] after a claim that a numbered web source supports. A search excerpt is not a full manual.")
    return ASSISTANT_ROLE + ("\n\nTHIS MESSAGE\n- " + "\n- ".join(extra) if extra else "\n\nTHIS MESSAGE") + "\n- " + str(response_contract.get("instructions") or "")


def _sse_frame(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _ai_max_tokens_for(task):
    if task == "analytics":
        return 800
    if task in ("board_ops", "visual"):
        return 550
    if task in ("maintenance_question", "history"):
        return 520
    return 650


def _ai_own_attachments(messages):
    """Older versions saved a picture again on every later message. Only the message it was sent with keeps it."""
    seen=set();out=[]
    for m in messages or []:
        ids=[i for i in (m.get("attachment_ids") or []) if i not in seen]
        seen.update(ids)
        out.append({**m,"attachment_ids":ids} if m.get("attachment_ids") else m)
    return out

_PICTURE_WORDS=re.compile(r"\b(?:picture|photo|image|pic|screenshot|video|invoice|receipt|work order|poz[aăe]\w*|imagin\w*|factur\w*|foto\w*|imagen\w*|recibo)\b|фото|картинк|снимк|видео|накладн|счет|счёт",re.I)


def _maintenance_tokens(value):
    text=str(value or "").lower()
    replacements={"turbina":"turbo turbocharger","турбина":"turbo turbocharger","турбо":"turbo","presiune":"pressure boost",
    "давление":"pressure boost","pierde aer":"air leak","scapa aer":"air leak","scapă aer":"air leak","утечка воздуха":"air leak",
    "frana":"brake","frână":"brake","тормоз":"brake","тормоза":"brake","motor":"engine","двигатель":"engine",
    "ulei":"oil","масло":"oil","temperatura":"temperature","температура":"temperature","frig":"cooling reefer",
    "remorca":"trailer","remorcă":"trailer","прицеп":"trailer","camion":"truck","грузовик":"truck",
    "baterie":"battery","аккумулятор":"battery"}
    for a,b in replacements.items(): text=text.replace(a,b)
    return set(re.findall(r"[a-z0-9ăâîșşțţа-яё_-]{3,}",text,re.I))

RELATED_CASES_PROMPT = """Rerank real Kurtex fleet history for this maintenance component. Understand Romanian, English, Russian,
mixed mechanic slang, misspellings, symptoms and indirect failure descriptions.
A useful match may directly name the component, describe a strongly associated failure mode, or describe a connected
subsystem issue that is diagnostically useful. Do NOT match generic maintenance because words such as oil, engine,
truck or service overlap. Routine oil change is NOT a Turbocharger match; low boost, charge-air leak, actuator,
turbo oil leak, abnormal whistle or underboost can be relevant without the word turbocharger.
Return ONLY JSON: {"matches":[{"id":"exact case id","score":0-100,"reason":"short concrete reason"}]}
Use exact IDs only. Use a relevance rubric, not probability: 90-100 requires same component and same failure mode, compatible equipment and no contradictory codes; 60-89 is only partial relevance. Return only scores of 90 or higher; an empty list is correct when no strong match exists. Never pad the list.
PART:
%s
CANDIDATES:
%s"""
