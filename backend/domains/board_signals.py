"""Pure maintenance signal extraction and shop relevance primitives."""
from __future__ import annotations
import re

_IGNORED_SHOP_VALUES = {"", "-", "--", "n/a", "na", "none", "tbd", "unknown", "test", "yard"}

def _clean_shop(value):
    raw = re.sub(r"\s+", " ", str(value or "").strip())
    if raw.lower() in _IGNORED_SHOP_VALUES or len(raw) < 2:
        return ""
    return raw[:140]

def _parse_amount(value):
    raw = re.sub(r"[^0-9.]", "", str(value or "").strip())
    if not raw:
        return None
    try:
        num = float(raw)
    except ValueError:
        return None
    return round(num, 2) if 0 < num <= 250000 else None

_AI_NOISE_TERMS = {
    "the", "and", "for", "with", "from", "that", "this", "was", "are", "not", "but", "has", "have",
    "had", "into", "out", "too", "very", "about", "just", "now", "here", "there", "then", "than",
    "been", "being", "will", "would", "could", "should", "can", "did", "does", "all", "any", "some",
    "only", "also", "even", "still", "more", "much", "many", "most", "such", "other", "same", "each",
    "every", "both", "what", "which", "when", "where", "why", "how", "who", "trying", "try", "tried",
    "thing", "things", "stuff", "something", "anything", "nothing", "everything", "blah", "misc",
    "said", "says", "say", "tell", "told", "look", "looked", "looking", "make", "made", "know",
    "truck", "trailer", "reefer", "unit", "driver", "vehicle", "agent", "dispatch", "dispatcher",
    "case", "cases", "issue", "issues", "problem", "problems", "report", "reported", "repair",
    "repairs", "shop", "yard", "bay", "eta", "status", "priority", "stage", "load", "pickup",
    "delivery", "jbs", "meijer", "broker", "opendeck", "empty", "standard", "normal", "high",
    "medium", "low", "open", "closed", "done", "resolved", "assigned", "unassigned", "note",
    "notes", "comment", "comments", "update", "updated", "call", "called", "calling", "check",
    "checked", "checking", "wait", "waiting", "awaiting", "need", "needs", "needed", "please",
    "help", "info", "information", "none", "null", "true", "false", "text", "msg", "work",
    "working", "fix", "fixed", "broken", "send", "sent", "got", "get", "today", "yesterday",
    "morning", "night", "tonight", "asap", "test", "testing", "tests", "tester", "dummy",
    "sample", "example", "placeholder", "asdf", "qwerty", "fake", "debug", "temp", "n/a",
}

_AI_SYSTEM_KEYWORDS = (
    ("cooling", "Cooling", {"coolant", "cool", "radiator", "overheat", "thermostat", "antifreeze", "waterpump", "fan", "fanclutch", "degas", "reservoir", "heater"}),
    ("brakes", "Brakes", {"brake", "abs", "chamber", "slack", "adjust", "caliper", "rotor", "drum", "lining", "pad", "gladhand", "maxibrake"}),
    ("air", "Air / Suspension", {"airbag", "airline", "compressor", "governor", "leveling", "suspension", "leaf", "spring", "bushing", "shock", "dryer", "purge"}),
    ("electrical", "Electrical", {"battery", "alternator", "starter", "voltage", "volt", "crank", "solenoid", "wiring", "harness", "fuse", "relay", "dead", "ecm"}),
    ("emissions", "DEF / Aftertreatment", {"def", "dpf", "regen", "scr", "nox", "egr", "aftertreatment", "soot", "derate", "doc", "dosing", "exhaust"}),
    ("tires", "Tires & Wheels", {"tire", "steer", "blowout", "flat", "rim", "lug", "stud", "hub", "wheel", "seal", "bearing", "spindle", "align", "tread", "valve", "autoinflation", "inflation", "atis"}),
    ("reefer", "Reefer Unit", {"thermoking", "carrier", "shutdown", "defrost", "freon", "refriger", "condenser", "evaporator", "micro", "temp"}),
    ("fuel", "Fuel System", {"fuel", "injector", "primer", "priming", "separator", "gel"}),
    ("drivetrain", "Drivetrain / Axles", {"transmission", "clutch", "driveshaft", "ujoint", "differential", "axle", "yoke", "flywheel", "pto", "gearbox"}),
    ("body", "Body / Lights / DOT", {"windshield", "mirror", "headlight", "taillight", "marker", "clearance", "bumper", "door", "hinge", "latch", "mudflap", "wiper", "dot"}),
    ("towing", "Towing / Roadside", {"tow", "wrecker", "winch", "lockout", "roadside"}),
)

_AI_GENERIC_SYMPTOM_TOKENS = {
    "leak", "leaking", "leaks", "hose", "line", "lines", "light", "lights", "sensor", "switch",
    "valve", "clamp", "cap", "seal", "wire", "wiring", "pipe", "tube", "low", "high", "damage",
    "damaged", "loose", "missing", "worn", "bad", "old", "new", "front", "rear", "left", "right",
    "side", "driver", "passenger", "upper", "lower", "small", "big", "noise", "sound", "smell",
}
_SHARED_SHOP_SYSTEMS = {"brakes", "tires", "air", "electrical", "body", "towing"}
_SHOP_STATE_RE = re.compile(
    r"(?:,\s*|\s+)(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|"
    r"MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|"
    r"AB|BC|MB|NB|NL|NS|ON|PE|QC|SK)\b"
)

def _equipment_family(vtype: str) -> str:
    v = str(vtype or "").strip().lower()
    if not v:
        return ""
    if v in ("truck", "tractor", "semi", "daycab", "sleeper", "cab"):
        return "truck"
    if v in ("reefer", "trailer", "dry_van", "dryvan", "van", "flatbed", "chassis"):
        return "trailer"
    return v

def _extract_state_codes(*texts: str) -> set[str]:
    states: set[str] = set()
    for t in texts:
        s = str(t or "").strip()
        if not s:
            continue
        for m in _SHOP_STATE_RE.finditer(s):
            states.add(m.group(1).upper())
    return states

_AI_CODE_RE = re.compile(r"\b(?:spn\s*-?\s*\d{1,6}|fmi\s*-?\s*\d{1,2}|[pbuc]\d{4})\b", re.IGNORECASE)

def _ai_stem(word: str) -> str:
    w = word.lower().strip("-_")
    if len(w) <= 3 or any(ch.isdigit() for ch in w):
        return w
    if w.endswith("ies") and len(w) > 5:
        return w[:-3] + "y"
    if w.endswith("ing") and len(w) > 6:
        stem = w[:-3]
        return stem if stem[-1:] not in ("a", "e", "i", "o", "u") else w[:-3]
    if w.endswith("ed") and len(w) > 5:
        return w[:-2]
    if w.endswith("es") and len(w) > 5:
        return w[:-2]
    if w.endswith("s") and not w.endswith("ss") and len(w) > 4:
        return w[:-1]
    return w

def _ai_extract_notes_text(c) -> str:
    parts = []
    for n in (c.get("workspace_notes") or []):
        if (isinstance(n, dict) and not n.get("deleted_at") and not n.get("system")
                and str(n.get("author_id") or "").lower() != "system" and str(n.get("text") or "").strip()):
            parts.append(str(n["text"]))
    if c.get("comments"):
        parts.append(str(c["comments"]))
    raw_notes = c.get("notes")
    if isinstance(raw_notes, str) and raw_notes.strip() and not raw_notes.lstrip().startswith("[{"):
        parts.append(raw_notes)
    return " ".join(parts)

def _ai_tokenize(text: str) -> set[str]:
    tokens = set()
    for raw in re.findall(r"[a-z0-9][a-z0-9_-]{1,}", (text or "").lower()):
        if raw in _AI_NOISE_TERMS or raw.isdigit():
            continue
        stemmed = _ai_stem(raw)
        if len(stemmed) < 3 or stemmed in _AI_NOISE_TERMS:
            continue
        tokens.add(stemmed)
    return tokens

def _ai_extract_codes(text: str) -> set[str]:
    return {
        re.sub(r"[\s-]+", "", m.group(0)).upper()
        for m in _AI_CODE_RE.finditer(text or "")
    }

def _ai_detect_systems(raw_text: str, tokens: set[str]) -> tuple[set[str], dict[str, str]]:
    raw_words = set(re.findall(r"[a-z0-9]+", (raw_text or "").lower()))
    probe = raw_words | tokens
    keys = set()
    labels = {}
    for key, label, kws in _AI_SYSTEM_KEYWORDS:
        if probe & kws:
            keys.add(key)
            labels[key] = label
    return keys, labels

def _ai_extract_signals(c) -> dict:
    issue = str(c.get("issue_text") or c.get("description") or "")
    primary_text = " ".join(
        str(c.get(k) or "") for k in ("issue_text", "description", "part_number")
    )
    note_text = _ai_extract_notes_text(c)
    full_text = f"{primary_text} {note_text}"
    primary_tokens = _ai_tokenize(primary_text)
    note_tokens = _ai_tokenize(note_text)
    all_tokens = primary_tokens | note_tokens
    codes = _ai_extract_codes(full_text)
    systems, system_labels = _ai_detect_systems(full_text, all_tokens)
    return {
        "issue_key": " ".join(re.findall(r"[a-z0-9]+", issue.lower())),
        "issue_tokens": _ai_tokenize(issue),
        "primary_tokens": primary_tokens,
        "note_tokens": note_tokens,
        "all_tokens": all_tokens,
        "codes": codes,
        "systems": systems,
        "system_labels": system_labels,
    }

def _resolution_note(c):
    notes = [n for n in (c.get("workspace_notes") or []) if isinstance(n, dict) and not n.get("deleted_at") and str(n.get("text") or "").strip()]
    if notes:
        txt = re.sub(r"\s+", " ", str(notes[-1]["text"])).strip()
        return "" if txt.lower() in _IGNORED_SHOP_VALUES else txt[:160]
    for key in ("notes", "comments"):
        val = c.get(key)
        if not isinstance(val, str):
            continue
        txt = re.sub(r"\s+", " ", val.strip())
        if txt and not txt.startswith("[{") and txt.lower() not in _IGNORED_SHOP_VALUES:
            return txt[:160]
    return ""

