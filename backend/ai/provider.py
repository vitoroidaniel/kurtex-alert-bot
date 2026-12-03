"""provider: cohesive Kurtex feature implementation.

Dependencies are explicitly injected at composition. No import of api.server.
"""
import json
import os
import re
import urllib.parse, urllib.request
from backend.ai.ai_intent import TASK_WORDS
from flask import g
from flask import request


def register_provider(*,
    logger,
):
    CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
    CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
    KURTEX_AI_MODEL=os.getenv("KURTEX_AI_MODEL","@cf/meta/llama-4-scout-17b-16e-instruct").strip()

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
        return any(p in text for p in phrases) or bool(re.fullmatch(r"(?:what(?:'s| is) (?:this|that|it)|this|that|identify this|explain this|read this|summarize this)[?.! ]*", text))

    KURTEX_AI_FAST_TEXT_MODEL = os.getenv("KURTEX_AI_FAST_TEXT_MODEL", "@cf/meta/llama-3.1-8b-instruct-fast").strip()

    def _cf_ai_prepare(messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None, stream=False, model_override=None):
        if not CLOUDFLARE_ACCOUNT_ID or not CLOUDFLARE_API_TOKEN:
            raise RuntimeError("Workers AI is not configured")
        image_inputs = images or ([image_data_url] if image_data_url else [])
        chosen_model = model_override or (KURTEX_AI_MODEL if image_inputs else (KURTEX_AI_FAST_TEXT_MODEL or KURTEX_AI_MODEL))
        url=f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{chosen_model}"
        payload_messages=[dict(m) for m in messages]
        payload_body={"messages":payload_messages,"max_tokens":max_tokens,"temperature":temperature}
        if stream:
            payload_body["stream"]=True
        if image_inputs:
            for i in range(len(payload_messages)-1,-1,-1):
                if payload_messages[i].get("role")=="user":
                    payload_messages[i]["content"]=[{"type":"text","text":str(payload_messages[i].get("content") or "")}] + [
                        {"type":"image_url","image_url":{"url":u}} for u in image_inputs[:12]]
                    break
        headers={"Authorization":f"Bearer {CLOUDFLARE_API_TOKEN}","Content-Type":"application/json"}
        if stream:
            headers["Accept"]="text/event-stream, application/json"
        return urllib.request.Request(url,data=json.dumps(payload_body).encode("utf-8"),method="POST",headers=headers)

    def _extract_cf_text(value):
        if value is None:return ""
        if isinstance(value,str):return value
        if isinstance(value,list):return "\n".join(filter(None,(_extract_cf_text(x) for x in value)))
        if isinstance(value,dict):
            for key in ("response","content","text","generated_text","output_text"):
                if key in value:
                    found=_extract_cf_text(value.get(key))
                    if found:return found
            if isinstance(value.get("choices"),list) and value["choices"]:
                found=_extract_cf_text(value["choices"][0])
                if found:return found
            if value.get("message") is not None:
                found=_extract_cf_text(value["message"])
                if found:return found
        return ""

    def _cf_ai(messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None):
        image_inputs = images or ([image_data_url] if image_data_url else [])
        models_to_try = [KURTEX_AI_MODEL] if image_inputs or KURTEX_AI_FAST_TEXT_MODEL == KURTEX_AI_MODEL else [KURTEX_AI_FAST_TEXT_MODEL, KURTEX_AI_MODEL]
        last_err = None
        payload = None
        for idx, mdl in enumerate(models_to_try):
            req=_cf_ai_prepare(messages,max_tokens,temperature,image_data_url,images,stream=False,model_override=mdl)
            try:
                with urllib.request.urlopen(req,timeout=18 if idx==0 and len(models_to_try)>1 else 35) as resp:
                    payload=json.loads(resp.read().decode("utf-8"))
                if isinstance(payload,dict) and payload.get("success") is False:
                    raise RuntimeError("Workers AI API returned an error")
                text=_extract_cf_text((payload or {}).get("result") if isinstance(payload,dict) else payload)
                if text:
                    return text.strip()
            except Exception as e:
                last_err = e
                logger.warning("Workers AI model %s attempt failed: %s", mdl, e)
                continue
        if isinstance(last_err, RuntimeError):
            raise last_err
        raise RuntimeError("Workers AI request failed")

    def _cf_ai_stream(messages, max_tokens=900, temperature=0.2, image_data_url=None, images=None):
        """Yield incremental response chunks from Workers AI SSE, falling back to non-stream JSON."""
        image_inputs = images or ([image_data_url] if image_data_url else [])
        models_to_try = [KURTEX_AI_MODEL] if image_inputs or KURTEX_AI_FAST_TEXT_MODEL == KURTEX_AI_MODEL else [KURTEX_AI_FAST_TEXT_MODEL, KURTEX_AI_MODEL]
        resp = None
        for idx, mdl in enumerate(models_to_try):
            req=_cf_ai_prepare(messages,max_tokens,temperature,image_data_url,images,stream=True,model_override=mdl)
            try:
                resp=urllib.request.urlopen(req,timeout=18 if idx==0 and len(models_to_try)>1 else 40)
                break
            except Exception as e:
                logger.warning("Workers AI stream model %s failed: %s", mdl, e)
                if idx == len(models_to_try) - 1:
                    if isinstance(e, urllib.error.HTTPError):
                        raise RuntimeError(f"Workers AI HTTP {getattr(e,'code','error')}")
                    raise RuntimeError("Workers AI request failed")
        with resp:
            ctype=str(resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in ctype:
                payload=json.loads(resp.read().decode("utf-8"))
                if isinstance(payload,dict) and payload.get("success") is False:
                    raise RuntimeError("Workers AI API returned an error")
                full=_extract_cf_text((payload or {}).get("result") if isinstance(payload,dict) else payload)
                if not full:
                    raise RuntimeError("Workers AI returned no readable response")
                yield full.strip()
                return
            emitted=False
            for raw_line in resp:
                line=raw_line.decode("utf-8","replace").strip()
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                body=line[5:].strip()
                if body=="[DONE]":
                    break
                try:
                    chunk_obj=json.loads(body)
                except Exception:
                    continue
                delta=""
                if isinstance(chunk_obj,dict):
                    if isinstance(chunk_obj.get("response"),str):
                        delta=chunk_obj["response"]
                    elif isinstance(chunk_obj.get("choices"),list) and chunk_obj["choices"]:
                        c0=chunk_obj["choices"][0] or {}
                        delta=str(((c0.get("delta") or {}).get("content")) or ((c0.get("message") or {}).get("content")) or c0.get("text") or "")
                if delta:
                    emitted=True
                    yield delta
            if not emitted:
                raise RuntimeError("Workers AI returned empty stream")

    return (
        CLOUDFLARE_ACCOUNT_ID,
        CLOUDFLARE_API_TOKEN,
        KURTEX_AI_MODEL,
        KURTEX_AI_SYSTEM,
        _ai_explicit_similar_case_request,
        _ai_visual_description_request,
        KURTEX_AI_FAST_TEXT_MODEL,
        _cf_ai_prepare,
        _extract_cf_text,
        _cf_ai,
        _cf_ai_stream,
    )
