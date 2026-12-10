"""Shared deterministic issue category policy, independent of storage."""
import re

DEFAULT_ISSUE_CATEGORIES = (
    "Windshield & Glass",
    "Tires & Wheel End",
    "Brakes & Air System",
    "Coolant & Cooling",
    "Engine & Aftertreatment (DEF/DPF)",
    "Electrical & Lights",
    "Reefer / Thermo King",
    "Transmission & Drivetrain",
    "Suspension & Steering",
    "Doors, Body & Liftgate",
    "PM & Oil Service",
    "DOT & Inspection",
    "Other / General",
)

def _sanitize_issue_categories(raw) -> list[str]:
    if not isinstance(raw, list):
        return list(DEFAULT_ISSUE_CATEGORIES)
    out = []
    seen = set()
    for item in raw:
        name = " ".join(str(item or "").split()).strip()[:64]
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        out.append(name)
        if len(out) >= 40:
            break
    return out if out else list(DEFAULT_ISSUE_CATEGORIES)

_CATEGORY_KEYWORD_RULES = (
    ("Windshield & Glass", ("windshield", "windscreen", "wiper", "glass", "mirror", "defroster", "rock chip", "cracked glass")),
    ("Tires & Wheel End", ("tire", "tyre", "flat", "blowout", "puncture", "rim", "wheel seal", "hub", "hubcap", "lug nut", "mudflap", "steer tire", "drive tire", "tread")),
    ("Brakes & Air System", ("brake", "air leak", "air bag", "air line", "chamber", "slack adjuster", "abs", "gladhand", "compressor", "governor", "drum", "rotor", "caliper", "bendix", "parking valve")),
    ("Coolant & Cooling", ("coolant", "radiator", "water pump", "thermostat", "overheat", "antifreeze", "hose clamp", "fan clutch", "surge tank", "reservoir")),
    ("Reefer / Thermo King", ("reefer", "thermo king", "thermoking", "carrier unit", "setpoint", "freon", "refriger", "evaporator", "chute", "return air", "temp alarm", "alarm code")),
    ("Engine & Aftertreatment (DEF/DPF)", ("engine", "check engine", "cel", "def", "dpf", "regen", "scr", "nox", "injector", "turbo", "oil leak", "fuel pump", "fuel filter", "fuel leak", "derate", "egr", "spn", "fmi", "exhaust")),
    ("Electrical & Lights", ("light", "lamp", "headlight", "marker light", "tail light", "blinker", "turn signal", "alternator", "battery", "starter", "wiring", "fuse", "harness", "pigtail", "7-way", "inverter")),
    ("Transmission & Drivetrain", ("transmission", "clutch", "gearbox", "shifting", "driveshaft", "u-joint", "differential", "rear end", "axle")),
    ("Suspension & Steering", ("suspension", "shock", "leaf spring", "kingpin", "tie rod", "alignment", "steering", "power steering", "air spring", "leveling valve")),
    ("Doors, Body & Liftgate", ("door", "hinge", "latch", "roll door", "swing door", "liftgate", "bumper", "fender", "roof", "floor", "landing gear", "icc bar", "fairing", "hood", "fifth wheel")),
    ("PM & Oil Service", ("pm service", "oil change", "preventive", "lube", "filter service", "grease", "a-service", "b-service")),
    ("DOT & Inspection", ("dot inspection", "annual inspection", "inspection sticker", "registration", "permit", "ifta", "cab card", "dot violation")),
)


def infer_issue_category(case_or_text, categories: list[str] | None = None) -> str:
    """AI/heuristic tagger that classifies a maintenance case into one of the configured categories."""
    cats = list(categories) if categories else list(DEFAULT_ISSUE_CATEGORIES)
    if isinstance(case_or_text, dict):
        parts = [
            case_or_text.get("issue_text"),
            case_or_text.get("description"),
            case_or_text.get("full_description"),
            case_or_text.get("comments"),
            case_or_text.get("notes"),
            " ".join(
                str(n.get("text") or "")
                for n in (case_or_text.get("workspace_notes") or [])
                if isinstance(n, dict) and not n.get("deleted_at")
            ),
        ]
        vtype = str(case_or_text.get("vehicle_type") or "").lower()
        hay = " ".join(str(p or "") for p in parts if p).lower()
    else:
        hay = str(case_or_text or "").lower()
        vtype = ""

    if not hay.strip():
        return ""

    # 1. Exact or token match against any custom manager-configured categories first
    cat_by_low = {c.lower(): c for c in cats}
    for c in cats:
        clow = c.lower()
        if clow in ("other / general", "other", "general"):
            continue
        if clow in hay:
            return c
        tokens = [t for t in re.split(r"[^a-z0-9]+", clow) if len(t) >= 4 and t not in ("system", "service", "general", "other", "aftertreatment")]
        if tokens and any(re.search(r"\b" + re.escape(tok), hay) for tok in tokens):
            # Also check built-in synonym rules below before committing if a stronger synonym matches
            pass

    # 2. Domain synonym scoring mapped onto the active category list
    best_cat = ""
    best_score = 0
    for canonical, keywords in _CATEGORY_KEYWORD_RULES:
        # Resolve canonical to a matching active category if present
        target_cat = cat_by_low.get(canonical.lower())
        if not target_cat:
            canon_prefix = canonical.split()[0].lower()
            target_cat = next((c for c in cats if canon_prefix in c.lower()), None)
        if not target_cat:
            continue
        score = 0
        for kw in keywords:
            if kw in hay:
                score += 2 if " " in kw or len(kw) >= 6 else 1
        if score > best_score:
            best_score = score
            best_cat = target_cat

    if best_cat:
        return best_cat

    # 3. Check custom category tokens
    for c in cats:
        clow = c.lower()
        if clow in ("other / general", "other", "general"):
            continue
        tokens = [t for t in re.split(r"[^a-z0-9]+", clow) if len(t) >= 3 and t not in ("and", "the", "for", "system", "service")]
        if tokens and any(re.search(r"\b" + re.escape(tok), hay) for tok in tokens):
            return c

    if vtype == "reefer":
        reefer_cat = next((c for c in cats if "reefer" in c.lower() or "thermo" in c.lower()), None)
        if reefer_cat:
            return reefer_cat

    fallback = next((c for c in cats if "other" in c.lower() or "general" in c.lower()), "")
    return fallback or (cats[-1] if cats else "Other / General")
