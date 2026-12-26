"""Bounded derived AI issue summaries; transactional cache with read-only legacy import."""
import re

_ISSUE_SUMMARY_MAX_WORDS = 5

def _issue_summary_fallback(text, limit=_ISSUE_SUMMARY_MAX_WORDS):
    words = re.sub(r"\s+", " ", str(text or "")).strip().split(" ")
    words = [w for w in words if w]
    if len(words) <= limit:
        return " ".join(words)
    return " ".join(words[:limit]).rstrip(",.;:-") + "вЂ¦"


def _issue_summary_clean(raw, limit=_ISSUE_SUMMARY_MAX_WORDS):
    line = next((ln for ln in str(raw or "").splitlines() if ln.strip()), "")
    line = re.sub(r"^(?:summary|issue|title)\s*[:\-]\s*", "", line.strip(), flags=re.I).strip(" \t\"'`*.")
    words = [w for w in re.split(r"\s+", line) if w]
    return " ".join(words[:limit])


def summarize(text, *, state, ai_call, logger):
    """Return a 2-5 word AI headline for a long issue text (cached); short text is returned unchanged."""
    import hashlib
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return "", False
    if len(text.split(" ")) <= _ISSUE_SUMMARY_MAX_WORDS:
        return text, False
    key = hashlib.sha1(text.lower().encode("utf-8")).hexdigest()
    try:
        cached = state.read().get(key)
    except Exception:
        logger.warning('Issue summary cache unavailable', exc_info=True)
        cached = None
    if isinstance(cached, str) and cached.strip():
        return cached, True
    try:
        answer = ai_call([
            {"role": "system", "content": "You write ultra-short headlines for fleet maintenance reports. Summarize the reported issue in 2 to 5 words as a plain noun phrase, in the same language as the report. Use no quotes, no punctuation at the end, no preamble. Output only the headline."},
            {"role": "user", "content": text[:900]},
        ], max_tokens=24, temperature=0.1)
        summary = _issue_summary_clean(answer)
    except Exception as exc:
        logger.warning("Issue summary failed: %s", exc)
        summary = ""
    if len(summary) < 3:
        return _issue_summary_fallback(text), False
    try:
        with state.edit() as entries:
            entries[key] = summary
            while len(entries) > 5000:
                entries.pop(next(iter(entries)))
    except Exception:
        # A derived cache failure must not prevent reading the actual case.
        logger.warning("Issue summary cache write failed", exc_info=True)
    return summary, True


