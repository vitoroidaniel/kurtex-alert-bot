"""Common display rules for native and legacy AI chat routes."""
import re

def chat_title(text):
    clean=re.sub(r"\s+"," ",str(text or "")).strip()
    if not clean:
        return "New maintenance chat"
    # Keep mobile/desktop conversation labels concise and scannable.
    words=clean.split()[:5]
    title=" ".join(words).strip(" -:,.!?;")
    return title or "New maintenance chat"

def strip_live_board_context(value):
    raw = str(value or "")
    cleaned = re.sub(r'\n*\[Live Board Summary\][\s\S]*$', '', raw, flags=re.I).strip()
    return cleaned or raw.strip()
