"""Compatibility facade for Parts Manual callers. Implementations live in backend.ai.parts."""
from __future__ import annotations
import urllib.request
from backend.storage.parts_manual_store import CATEGORIES, clean_payload, normalize_part_number
from .parts.identity import (
    TRUSTED_DOMAINS,
    MARKETPLACE_PRICE_BLOCKLIST,
    MARKETPLACE_SOURCE_NAMES,
    DISTRIBUTOR_PRICE_DOMAINS,
    SHOP_DISPLAY_NAMES,
    ACCESSORY_MISMATCH_TERMS,
    STANDALONE_SUBPART_TERMS,
    MAIN_ASSEMBLY_NOUNS,
    BAD_LISTING_CONDITION_TERMS,
    _host_from_url,
    _format_shop_name,
    _is_marketplace_url,
    _is_marketplace_source,
    NON_SHOP_HOST_TERMS,
    COMMERCIAL_SHOP_HOST_HINTS,
    _is_non_shop_url,
    _is_distributor_url,
    _is_commercial_shop_url,
    _is_category_or_search_url,
    _text_matches_part_number,
    _is_mismatched_accessory,
    BAD_IMAGE_HOSTS,
    BAD_WORDS,
    CATEGORY_HINTS,
    BAD_IMAGE_URL_PATTERNS,
    _is_usable_image_url,
    BAD_VEHICLE_IMAGE_TERMS,
    _extract_tokens,
    _PHOTO_OFF_TOPIC,
    _PHOTO_FAMILIES,
    _photo_code_match,
    component_families,
    component_identity_agrees,
    confirmed_identity,
    exact_identity_evidence,
    photo_matches_product,
    filter_product_photos,
    _guess_category,
)
from .parts.transport import (
    search_provider_configured,
    _search_error_kind,
    _secondary_search,
    _serper_post,
    _serper_post_uncached,
)
from .parts.search import (
    _IMAGE_CACHE,
    search_part_images,
    search_part_web,
    search_part_shopping,
)
from .parts.pricing import (
    _parse_price_float,
    _parse_usd_price,
    _extract_prices_from_text,
    _fmt_usd,
    _summarize_prices,
)
from .parts.page_parser import (
    _safe_public_url,
    _SafeRedirectHandler,
    _PartPageParser,
    _extract_product_ld,
    extract_urls,
    parse_reference_url,
)
from .parts.synthesis import (
    _extract_json_object,
    _heuristic_fallback,
)
from .parts.enrichment import (
    enrich_part_with_ai,
)
