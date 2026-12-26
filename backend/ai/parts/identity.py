"""Identifier normalization, component taxonomy and source-evidence policy."""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
import re
from urllib.parse import urlparse
from backend.core.parts_manual_rules import CATEGORIES, normalize_part_number

TRUSTED_DOMAINS = (
    "finditparts.com", "fleetpride.com", "bendix.com", "cummins.com", "detroitdiesel.com",
    "freightliner.com", "dtnatechlit.com", "paccar.com", "kenworth.com", "peterbilt.com",
    "peterbiltparts.com", "kenworthparts.com", "bigrigworld.com", "rushtruckcenters.com",
    "velocitytruckcenters.com", "trpparts.com", "coxfleet.com", "aurorapartstogo.com",
    "heavydutypros.com", "midwestwheel.com", "bergeytruckcenters.com", "khtruckparts.com",
    "fortpro.com", "dandlers.com", "allprodiesel.net", "tzparts.com",
    "trucksupplyparts.com", "texastruckmarket.com", "harbortruckparts.com", "dualane.com",
    "volvotrucks.us", "macktrucks.com", "thermoking.com", "carrier.com", "hendrickson-intl.com",
    "safholland.com", "meritor.com", "meritorpartsxpress.com", "wabco", "haldex.com",
    "dormanproducts.com", "dayco.com", "gates.com", "donaldson.com", "baldwinfilters.com",
    "fleetguard.com", "automann.com", "paiindustries.com", "stemco.com", "skf.com",
    "timken.com", "eaton.com", "allisontransmission.com", "truckpro.com", "vanderhaags.com",
    "napaonline.com", "raneystruckparts.com", "4statetrucks.com", "rockauto.com",
    "class8truckparts.com", "heavytruckparts.net", "partshawk.com", "truckid.com",
    "jacksonsupply", "jittruckparts.com", "velvac.com", "phillipsind.com", "grote.com",
    "truck-lite.com", "firestoneip.com", "contitech", "goodyear", "bosch", "delcoremy.com",
    "denso", "ohiopeterbilt.com", "dieselpartsdirect.com", "truckpartsandservice.com",
)

# Marketplaces excluded from repair-shop / distributor pricing (eBay, Amazon, consumer marketplaces)
MARKETPLACE_PRICE_BLOCKLIST = (
    "ebay.", "amazon.", "amzn.", "walmart.", "aliexpress.", "alibaba.",
    "temu.", "wish.", "mercari.", "offerup.", "craigslist.", "facebook.",
    "etsy.", "bonanza.", "dhgate.", "shein.", "rakuten.", "poshmark.",
    "target.", "bestbuy.", "newegg.", "sears.",
)

MARKETPLACE_SOURCE_NAMES = (
    "ebay", "amazon", "walmart", "aliexpress", "alibaba", "temu", "wish",
    "mercari", "offerup", "craigslist", "facebook", "etsy", "bonanza",
    "dhgate", "shein", "rakuten", "poshmark", "target", "best buy", "newegg",
)

DISTRIBUTOR_PRICE_DOMAINS = (
    "finditparts.com", "fleetpride.com", "jittruckparts.com", "class8truckparts.com",
    "partshawk.com", "truckpro.com", "raneystruckparts.com", "4statetrucks.com",
    "vanderhaags.com", "heavytruckparts.net", "truckid.com", "ohiopeterbilt.com",
    "peterbiltparts.com", "kenworthparts.com", "dieselpartsdirect.com",
    "meritorpartsxpress.com", "napaonline.com", "rockauto.com",
    "fortpro.com", "dandlers.com", "allprodiesel.net", "tzparts.com",
    "bigrigworld.com", "trpparts.com", "coxfleet.com", "aurorapartstogo.com",
    "rushtruckcenters.com", "velocitytruckcenters.com", "heavydutypros.com",
    "midwestwheel.com", "bergeytruckcenters.com", "khtruckparts.com",
    "paccarparts", "freightliner", "kenworth", "peterbilt", "volvotrucks", "macktrucks",
    "thermoking", "carrier", "bendix", "cummins", "detroitdiesel", "hendrickson",
    "automann", "paiindustries", "stemco", "donaldson", "fleetguard", "baldwinfilters",
)

SHOP_DISPLAY_NAMES = {
    "finditparts.com": "FinditParts",
    "fleetpride.com": "FleetPride",
    "jittruckparts.com": "JIT Truck Parts",
    "class8truckparts.com": "Class 8 Truck Parts",
    "partshawk.com": "PartsHawk",
    "truckpro.com": "TruckPro",
    "raneystruckparts.com": "Raney's Truck Parts",
    "4statetrucks.com": "4 State Trucks",
    "vanderhaags.com": "Vander Haag's",
    "heavytruckparts.net": "HeavyTruckParts",
    "truckid.com": "TRUCKiD",
    "ohiopeterbilt.com": "Ohio Peterbilt",
    "peterbiltparts.com": "Peterbilt Parts",
    "kenworthparts.com": "Kenworth Parts",
    "dieselpartsdirect.com": "Diesel Parts Direct",
    "meritorpartsxpress.com": "Meritor PartsXpress",
    "napaonline.com": "NAPA Auto Parts",
    "rockauto.com": "RockAuto",
    "fortpro.com": "Fortpro",
    "dandlers.com": "Dandlers",
    "allprodiesel.net": "All Pro Diesel",
    "tzparts.com": "TZ Parts",
    "bigrigworld.com": "Big Rig World",
    "trpparts.com": "TRP Parts",
    "coxfleet.com": "Cox Fleet",
    "aurorapartstogo.com": "Aurora Parts",
    "rushtruckcenters.com": "Rush Truck Centers",
    "velocitytruckcenters.com": "Velocity Truck Centers",
    "heavydutypros.com": "Heavy Duty Pros",
    "midwestwheel.com": "Midwest Wheel",
    "autozone.com": "AutoZone",
    "oreillyauto.com": "O'Reilly Auto Parts",
    "advanceautoparts.com": "Advance Auto Parts",
    "summitracing.com": "Summit Racing",
}

ACCESSORY_MISMATCH_TERMS = (
    "clevis kit", "pin kit", "clevis pin", "gasket", "seal kit", "repair kit",
    "rebuild kit", "hardware kit", "bolt kit", "mounting kit", "bushing kit",
    "dust boot", "boot kit", "o-ring", "oring", "pigtail", "wiring harness",
    "spring kit", "retainer", "core deposit", "core charge", "service manual",
    "decal", "sticker",
)

STANDALONE_SUBPART_TERMS = (
    "clevis", "yoke", "bracket", "bushing", "connector", "sleeve", "adapter",
)

MAIN_ASSEMBLY_NOUNS = (
    "chamber", "adjuster", "valve", "pump", "dryer", "sensor", "thermostat",
    "alternator", "starter", "turbo", "compressor", "air spring", "air bag",
    "caliper", "drum", "rotor", "hub", "radiator", "cylinder", "actuator",
    "filter", "injector", "manifold", "cooler", "module", "assembly", "shock",
    "governor", "mirror", "headlight", "lamp", "blower", "motor", "clutch",
)

BAD_LISTING_CONDITION_TERMS = (
    "used ", "salvage", "take-off", "take off", "core only", "for parts only",
)


def _host_from_url(url: str) -> str:
    return (urlparse(str(url or "")).hostname or "").lower().removeprefix("www.")


def _format_shop_name(url: str, fallback_source: str = "") -> str:
    host = _host_from_url(url)
    for dom, label in SHOP_DISPLAY_NAMES.items():
        if host == dom or host.endswith("." + dom):
            return label
    fb = re.sub(r"\s+", " ", str(fallback_source or "")).strip()
    if fb and "." not in fb and not fb.lower().startswith("http") and len(fb) <= 48:
        return fb
    if host:
        base = host.split(".")[0]
        cleaned = re.sub(r"[-_]+", " ", base).strip()
        if cleaned:
            return cleaned.title()
    return fb[:48] or "Commercial Distributor"


def _is_marketplace_url(url: str) -> bool:
    host = (urlparse(str(url or "")).hostname or "").lower()
    return any(b in host for b in MARKETPLACE_PRICE_BLOCKLIST)


def _is_marketplace_source(source: str) -> bool:
    low = re.sub(r"\s+", " ", str(source or "").lower()).strip()
    if not low:
        return False
    return any(m in low for m in MARKETPLACE_SOURCE_NAMES)


NON_SHOP_HOST_TERMS = (
    "forum", "reddit.", "youtube.", "youtu.be", "wikipedia.", "scribd.",
    "manualslib.", "issuu.", "slideshare.", "quora.", "pinterest.",
    "facebook.", "instagram.", "tiktok.", "linkedin.", "twitter.", "x.com",
    "blogspot.", "wordpress.", "medium.", "justanswer.",
)

COMMERCIAL_SHOP_HOST_HINTS = (
    "part", "truck", "diesel", "fleet", "tractor", "trailer", "peterbilt",
    "kenworth", "freightliner", "volvo", "mack", "meritor", "bendix",
    "cummins", "paccar", "chrome", "rig", "supply", "shop", "store",
    "auto", "motor", "brake", "suspension", "hydraul", "equip", "heavy",
    "trp", "oem", "industrial", "commercial",
)


def _is_non_shop_url(url: str) -> bool:
    if not url:
        return True
    parsed = urlparse(str(url))
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if path.endswith(".pdf"):
        return True
    return any(bad in host for bad in NON_SHOP_HOST_TERMS)


def _is_distributor_url(url: str) -> bool:
    if not url or _is_marketplace_url(url) or _is_non_shop_url(url):
        return False
    host = (urlparse(str(url or "")).hostname or "").lower()
    return any(d in host for d in DISTRIBUTOR_PRICE_DOMAINS)


def _is_commercial_shop_url(url: str) -> bool:
    if not url or _is_marketplace_url(url) or _is_non_shop_url(url):
        return False
    if _is_distributor_url(url):
        return True
    host = (urlparse(str(url or "")).hostname or "").lower()
    return any(h in host for h in COMMERCIAL_SHOP_HOST_HINTS)


def _is_category_or_search_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(str(url))
    path = (parsed.path or "").lower()
    query = (parsed.query or "").lower()
    if any(seg in path for seg in ("/search", "/category/", "/categories/", "/collections/", "/catalog/", "/browse/", "/parts-list")):
        return True
    if re.search(r"(?:^|&)(?:q|query|s|search|keyword)=", query):
        return True
    return False


def _text_matches_part_number(part_number: str, text: str) -> bool:
    pn_norm = normalize_part_number(part_number)
    if len(pn_norm) < 4:
        return True
    hay = str(text or "").lower()
    if not hay:
        return False
    # Boundary-aware match on whitespace/punctuation separated tokens AND hyphen/space collapsed tokens
    spaced = re.sub(r"[^a-z0-9]+", " ", hay)
    if re.search(rf"(?<![a-z0-9]){re.escape(pn_norm)}(?![a-z0-9])", spaced):
        return True
    # Also allow hyphenated/spaced part number variants like "SA-K043197" or "TRP-SAK043197"
    collapsed_tokens = [re.sub(r"[^a-z0-9]+", "", tok) for tok in re.findall(r"[a-z0-9][a-z0-9\-_/]{2,}", hay)]
    for tok in collapsed_tokens:
        if tok == pn_norm or (tok.endswith(pn_norm) and len(tok) - len(pn_norm) <= 4):
            return True
    return False


def _is_mismatched_accessory(query_context: str, item_title: str) -> bool:
    title_low = " " + re.sub(r"\s+", " ", str(item_title or "").lower()).strip() + " "
    if not title_low.strip():
        return False
    if any(bad in title_low for bad in BAD_LISTING_CONDITION_TERMS):
        return True
    q_low = " " + re.sub(r"\s+", " ", str(query_context or "").lower()).strip() + " "
    for term in ACCESSORY_MISMATCH_TERMS:
        if term in title_low and term not in q_low:
            if re.search(rf"\b(?:with|w/|incl(?:udes|uding)?\.?)\s+(?:a\s+|straight\s+|threaded\s+)?{re.escape(term)}", title_low):
                continue
            return True
    # Only reject standalone sub-part words (e.g. "clevis", "yoke") when the listing does NOT describe a full assembly
    # (so "SB3030CC 30/30 Spring Brake Chamber Combo Clevis" is accepted, while "Clevis for SAK043197" is rejected).
    has_assembly = any(noun in title_low for noun in MAIN_ASSEMBLY_NOUNS)
    if not has_assembly:
        for sub in STANDALONE_SUBPART_TERMS:
            if sub in title_low and sub not in q_low:
                return True
    return False

BAD_IMAGE_HOSTS = (
    "pinterest.", "shutterstock.", "istockphoto.", "gettyimages.", "alamy.",
    "dreamstime.", "123rf.", "depositphotos.", "vecteezy.", "freepik.",
    "facebook.com", "instagram.com", "tiktok.com", "youtube.com",
)

BAD_WORDS = {
    "seashell", "snail", "mollusc", "animal", "flower", "recipe", "toy", "lego",
    "cartoon", "clipart", "vector icon", "logo", "wallpaper", "meme", "coloring page",
}

CATEGORY_HINTS = {
    "air": "heavy duty semi truck air suspension pneumatic",
    "brakes": "heavy duty semi truck air brake",
    "engine": "heavy duty diesel semi truck engine",
    "electrical": "heavy duty semi truck electrical",
    "aftertreatment": "heavy duty diesel truck DPF DEF SCR aftertreatment",
    "reefer": "Thermo King Carrier semi trailer reefer",
    "trailer": "heavy duty semi trailer chassis",
}
BAD_IMAGE_URL_PATTERNS = (
    "no-image", "no_image", "noimage", "placeholder", "coming-soon", "coming_soon",
    "not-available", "not_available", "default-product", "default_product",
    "default-image", "default_image", "missing-image", "image-not-found",
    "brand-logo", "site-logo", "/logo.", "/logos/", "favicon", "no-photo", "nophoto",
)


def _is_usable_image_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    low = url.lower()
    path_only = low.split("?")[0]
    if any(ext in path_only for ext in (".svg", ".ico", ".gif")):
        return False
    if any(bad in path_only for bad in BAD_IMAGE_URL_PATTERNS):
        return False
    host = (urlparse(url).hostname or "").lower()
    if any(bad in host for bad in BAD_IMAGE_HOSTS):
        return False
    return True


BAD_VEHICLE_IMAGE_TERMS = (
    "for sale", "dry van", "flatbed trailer", "reefer trailer", "box truck",
    "semi truck", "semi trailer", "dealership", "trucking company", "highway",
    "fleet photo", "stock photo", "wallpaper", "youtube", "blog post",
    "owner operator", "freight broker", "logistics", "dot inspection",
)


def _extract_tokens(text: str) -> set[str]:
    stop = {
        "and", "the", "for", "with", "heavy", "duty", "truck", "semi", "trailer",
        "tractor", "reefer", "fleet", "commercial", "vehicle", "part", "parts",
        "oem", "genuine", "replacement", "new", "unit", "kit",
    }
    return {w for w in re.findall(r"[a-z0-9]{2,}", (text or "").lower()) if w not in stop}



# Photo evidence is deliberately stricter than catalog search or price lookup.
_PHOTO_OFF_TOPIC = re.compile(
    r"\b(?:purina|pedigree|dog food|cat food|pet food|pets? warehouse|kibble|"
    r"dog treats?|cat litter|pet supplies|shampoo|cosmetics|perfume|"
    r"chicken rice|smartblend|cereal|sneakers|dress|furniture|"
    r"stock photo|wallpaper|banner|placeholder|logo|"
    r"trailer for sale|truck for sale|dealership)\b", re.I)
_PHOTO_FAMILIES = (
    r"\bslack adjusters?\b", r"\b(?:air springs?|air bags?)\b",
    r"\bpurge valves?\b", r"\b(?:air brake|relay|quick release|check|governor) valves?\b",
    r"\b(?:air compressors?|turbochargers?|water pumps?|fuel pumps?)\b",
    r"\b(?:shock absorbers?|brake calipers?|brake drums?|brake rotors?)\b",
    r"\bbrake chambers?\b", r"\b(?:air dryers?|desiccant cartridges?)\b",
    r"\b(?:oil|fuel|hydraulic|air|coolant) filters?\b",
    r"\bthermostats?\b", r"\b(?:pressure|temperature|speed) sensors?\b",
    r"\b(?:hub caps?|wheel seals?)\b", r"\b(?:alternators?|starters?)\b",
    r"\b(?:level(?:l?ing)?|height control|ride height control) valves?\b",
    r"\b(?:double|dual|twin) springs?\b",
    r"\b(?:brake chamber fittings?|spring[- ]loaded fittings?|brake chamber connectors?)\b",
)

def _photo_code_match(code: str, value: str) -> bool:
    code = normalize_part_number(code)
    if len(code) < 4:
        return False
    # Do not match numeric substrings or arbitrary supplier IDs as part numbers.
    from urllib.parse import unquote
    hay = unquote(str(value or "")).lower()
    pattern = r"(?<![a-z0-9])" + r"[-_. /]*".join(map(re.escape, code.lower())) + r"(?![a-z0-9])"
    return bool(re.search(pattern, hay))


def component_families(text):
    text = re.sub(r"\b(?:automatic )?brake adjusters?\b|\badjuster[- ]slack\b",
                  "slack adjuster", str(text or ""), flags=re.I)
    text = re.sub(r"\b(?:fitting|connector)\s+(?:for\s+)?(?:the\s+)?brake chamber\b",
                  "brake chamber fitting", text, flags=re.I)
    families = {p for p in _PHOTO_FAMILIES if re.search(p, text, re.I)}
    if r"\bpurge valves?\b" in families:
        families.discard(r"\b(?:air dryers?|desiccant cartridges?)\b")
    if any("fittings?" in p for p in families):
        families.discard(r"\bbrake chambers?\b")
    return families


def component_identity_agrees(canonical, name):
    expected = component_families(canonical)
    actual = component_families(name)
    if not expected:
        return str(canonical or "").strip().casefold() == str(name or "").strip().casefold()
    compatible = expected == actual and not _is_mismatched_accessory(canonical, name)
    # Qualifiers explicitly confirmed by a manager must not disappear.
    if re.search(r"\bwith\s+(?:a\s+)?spring\b", canonical, re.I):
        compatible = compatible and bool(re.search(r"\bspring\b", str(name), re.I))
    return bool(compatible)


_identity_source = None
_identity_override = ContextVar("confirmed_identity_source", default=None)


def use_identity_source(lookup):
    """Where agent-confirmed names come from in this process. None: the SQLite catalog."""
    global _identity_source
    _identity_source = lookup


@contextmanager
def identity_from(lookup):
    """Read confirmed names through an open transaction instead of a second connection."""
    token = _identity_override.set(lookup)
    try:
        yield
    finally:
        _identity_override.reset(token)


def _verified_identity(part_number):
    lookup = _identity_override.get() or _identity_source
    if lookup is None:
        from backend.storage.parts_manual_store import get_verified_identity as lookup
    return lookup(part_number)


def confirmed_identity(part_number, name=""):
    known = _verified_identity(part_number) if part_number else None
    if not known:
        return None
    canonical, category = known
    return (name if component_identity_agrees(canonical, name) else canonical, category)

def exact_identity_evidence(part_number, rows, name=""):
    """Reject search/listing noise and accessory pages before AI sees them."""
    if not part_number:
        return list(rows or [])
    expected = component_families(name)
    out = []
    for row in rows or []:
        title = str(row.get("title") or "")
        url = str(row.get("url") or "")
        if not title or _is_category_or_search_url(url) or _PHOTO_OFF_TOPIC.search(title):
            continue
        if not (_photo_code_match(part_number, title) or
                _photo_code_match(part_number, urlparse(url).path)):
            continue
        actual = component_families(title)
        if expected and actual and expected.isdisjoint(actual):
            continue
        if name and normalize_part_number(name) != normalize_part_number(part_number) and _is_mismatched_accessory(name, title):
            continue
        if not name and re.search(r"\b(?:fits|compatible with|replacement for|for use with)\b", title, re.I):
            continue
        out.append(row)
    return out


def photo_matches_product(photo: dict, part_number: str, name: str = "", manufacturer: str = "") -> bool:
    if not isinstance(photo, dict):
        return False
    image = str(photo.get("image_url") or "")
    source_url = str(photo.get("source_url") or "")
    title = str(photo.get("title") or "")
    source = str(photo.get("source") or "")
    if not _is_usable_image_url(image) or not source_url.startswith(("https://", "http://")):
        return False
    if _is_category_or_search_url(source_url):
        return False
    from urllib.parse import unquote
    image_path = unquote(urlparse(image).path)
    hay = " ".join((title, source, source_url, image_path)).replace("-", " ").replace("_", " ")
    if _PHOTO_OFF_TOPIC.search(hay) or any(b in hay.lower() for b in BAD_WORDS):
        return False
    if any(b in (urlparse(source_url).hostname or "").lower() for b in BAD_IMAGE_HOSTS):
        return False
    from backend.ai.parts_ai_lookup import confirmed_identity
    known = confirmed_identity(part_number, name)
    if known:
        name = known[0]
    context = f"{name} {manufacturer}".strip()
    if context and _is_mismatched_accessory(context, title):
        return False
    expected = component_families(context)
    actual = component_families(title)
    if known and expected and (not actual or not expected.intersection(actual)):
        return False
    if expected and actual and not expected.intersection(actual):
        return False
    if len(normalize_part_number(part_number)) >= 4:
        # A product page URL by itself is not evidence for every image on that page.
        return _photo_code_match(part_number, title) or _photo_code_match(part_number, image_path)
    # For name-only searches require the manufacturer and all meaningful name words.
    words = {w for w in _extract_tokens(name) if len(w) >= 3 and not w.isdigit()}
    brand = _extract_tokens(manufacturer)
    title_words = _extract_tokens(title)
    return bool(len(words) >= 2 and brand and brand <= title_words and words <= title_words)

def filter_product_photos(photos, part_number: str, name: str = "", manufacturer: str = "") -> list[dict]:
    result = []
    seen = set()
    for photo in photos or []:
        if not photo_matches_product(photo, part_number, name, manufacturer):
            continue
        url = photo["image_url"]
        if url not in seen:
            seen.add(url)
            result.append(photo)
        if len(result) >= 8:
            break
    return result
def _guess_category(text: str, fallback: str = "other") -> str:
    if fallback in CATEGORIES and fallback != "other":
        return fallback
    low = (text or "").lower()
    if any(w in low for w in ("reefer", "thermo king", "thermoking", "carrier transicold", "refriger", "evaporator", "condenser")):
        return "reefer"
    if any(w in low for w in ("dpf", "def ", "scr", "nox", "doser", "aftertreatment", "soot", "regen")):
        return "aftertreatment"
    if any(w in low for w in ("brake", "slack adjuster", "drum", "rotor", "caliper", "abs", "shoe", "chamber")):
        return "brakes"
    if any(w in low for w in ("air spring", "air bag", "airbag", "air dryer", "purge", "leveling valve", "height control", "governor", "compressor", "shock absorber", "bellows", "air tank")):
        return "air"
    if any(w in low for w in ("alternator", "starter", "battery", "sensor", "harness", "relay", "fuse", "light", "lamp", "pigtail", "voltage", "solenoid")):
        return "electrical"
    if any(w in low for w in ("fifth wheel", "kingpin", "landing gear", "gladhand", "mudflap", "wheel seal", "hub", "bearing", "axle", "trailer")):
        return "trailer"
    if any(w in low for w in ("turbo", "thermostat", "radiator", "water pump", "coolant", "belt", "tensioner", "injector", "fuel filter", "oil filter", "egr", "engine", "fan clutch", "cummins", "dd15", "dd13")):
        return "engine"
    return fallback if fallback in CATEGORIES else "other"
