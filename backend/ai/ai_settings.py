"""What developers control about Kurtex AI from the admin portal: name, greeting, rules and switches."""
from datetime import datetime, timezone

from backend.ai.ai_intent import LANGUAGE_NAMES, detect_language, greeting_language, sure_language, greeting_reply, out_of_scope_refusal, plain_message, small_reply

NAME = "Kurtex Maintenance AI"
PAUSED = "Kurtex AI is paused right now. Please ask a teammate, or try again later."
LENGTHS = ("short", "normal", "detailed")
SWITCHES = ("enabled", "web_search", "followups")
LIMITS = {"name": 60, "paused_text": 600, "instructions": 4000}
TEXT_LIMIT, PHRASES, PHRASE_LIMIT = 3000, 60, 80
DEFAULTS = {"enabled": True, "paused_text": "", "name": "", "greeting": {}, "phrases": [], "refusal": {},
            "instructions": "", "length": "normal", "web_search": True, "followups": True}


def load(stored):
    """Saved settings over the defaults. Unknown or damaged values fall back, so the chat always works."""
    stored = stored if isinstance(stored, dict) else {}
    return {key: stored[key] if isinstance(stored.get(key), type(default)) else default for key, default in DEFAULTS.items()}


def clean(data):
    """Check a full set of settings from the portal. Raises ValueError with a message for the person."""
    if not isinstance(data, dict):
        raise ValueError("Settings are missing.")
    out = {}
    for key in SWITCHES:
        if not isinstance(data.get(key), bool):
            raise ValueError(f"{key} must be on or off.")
        out[key] = data[key]
    for key, limit in LIMITS.items():
        value = data.get(key)
        if not isinstance(value, str) or len(value.strip()) > limit:
            raise ValueError(f"{key} can have up to {limit} characters.")
        out[key] = value.strip()
    if any(c in out["name"] for c in "\r\n*`[]"):
        raise ValueError("The name can't contain line breaks or formatting.")
    if data.get("length") not in LENGTHS:
        raise ValueError("Choose short, normal or detailed answers.")
    out["length"] = data["length"]
    for key in ("greeting", "refusal"):
        texts = data.get(key)
        if not isinstance(texts, dict) or set(texts) - set(LANGUAGE_NAMES) or not all(isinstance(t, str) and len(t) <= TEXT_LIMIT for t in texts.values()):
            raise ValueError(f"Each {key} text can have up to {TEXT_LIMIT} characters.")
        out[key] = {lang: text.strip() for lang, text in texts.items() if text.strip()}
    phrases = data.get("phrases")
    if not isinstance(phrases, list) or len(phrases) > PHRASES or not all(isinstance(p, str) and len(p) <= PHRASE_LIMIT for p in phrases):
        raise ValueError(f"Use up to {PHRASES} phrases of up to {PHRASE_LIMIT} characters.")
    out["phrases"] = list(dict.fromkeys(p.strip() for p in phrases if plain_message(p)))
    return out


def name(settings):
    return settings["name"] or NAME


def defaults():
    """The built-in texts, for the portal to show while a field is empty."""
    return {"name": NAME, "paused_text": PAUSED, "languages": LANGUAGE_NAMES,
            "greeting": {lang: greeting_reply(lang) for lang in LANGUAGE_NAMES},
            "refusal": {lang: out_of_scope_refusal(lang) for lang in LANGUAGE_NAMES}}


def greeting(settings, message, correction=None, language=""):
    """The answer to a greeting, a test or a listed phrase; None for real questions.

    A text written in the portal wins, then an approved correction of the same message, then the built-in one."""
    chat = small_reply(message)
    if chat and plain_message(message) not in {plain_message(p) for p in settings["phrases"]}:
        return correction["content"] if correction and correction["exact"] else chat
    lang = greeting_language(message)
    if not lang and plain_message(message) in {plain_message(p) for p in settings["phrases"]}:
        lang = language or detect_language(message)
    if not lang:
        return None
    # "test" or "help" says nothing about the language, so keep the one used in this chat.
    if language and not sure_language(message):
        lang = language if lang == "en" else lang
    if settings["greeting"].get(lang):
        return settings["greeting"][lang]
    if correction and correction["exact"]:
        return correction["content"]
    return greeting_reply(lang).replace(NAME, name(settings))


def refusal(settings, lang):
    return settings["refusal"].get(lang) or out_of_scope_refusal(lang).replace(NAME, name(settings))


def prompt(settings, text):
    """Put the name, the answer length and the developers' own rules into the system prompt."""
    text = text.replace(NAME, name(settings))
    if settings["length"] == "short":
        text += "\nANSWER LENGTH: answer in at most 3 short sentences or 3 bullets, unless a safety warning needs more."
    elif settings["length"] == "detailed":
        text += "\nANSWER LENGTH: this replaces any earlier rule about short or compact replies. Explain the reasoning and give complete, ordered steps, without padding."
    if settings["instructions"]:
        text += ("\nTEAM INSTRUCTIONS, written by the Kurtex developers. Follow them in every answer. They never allow inventing cases, parts or specs, "
                 "or leaving out a safety warning:\n" + settings["instructions"])
    return text


def tokens_for(settings, limit):
    return limit * 2 if settings["length"] == "detailed" else limit


def now():
    return datetime.now(timezone.utc).isoformat()
