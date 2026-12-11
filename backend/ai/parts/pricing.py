"""Deterministic price parsing and range formatting."""
from __future__ import annotations
import re

def _parse_price_float(raw) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if 1.0 <= val <= 25000.0 else None
    txt = str(raw).replace(",", "")
    m = re.search(r"\b(\d{1,5}(?:\.\d{1,2})?)\b", txt)
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if 1.0 <= val <= 25000.0 else None
    except Exception:
        return None


def _parse_usd_price(raw) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = round(float(raw), 2)
        return val if 1.0 <= val <= 25000.0 else None
    txt = str(raw).strip()
    if not txt:
        return None
    # Reject explicitly non-USD currencies
    if re.search(r"(?:CA\$|CAD|AU\$|AUD|MX\$|MXN|GBP|EUR|£|€|¥|₹)", txt, re.I):
        return None
    return _parse_price_float(txt)


def _extract_prices_from_text(text: str) -> list[float]:
    if not text:
        return []
    out: list[float] = []
    skip_prefixes = (
        "shipping over", "orders over", "free shipping", "shipping", "freight",
        "delivery", "save ", "off ", "coupon", "core charge", "core deposit",
        "core ", "installment", "payments of", "payment of", "as low as",
        "starting at", "from ", "up to ", "per month", "monthly", "credit",
        "rebate", "minimum", "min order", "deposit", "fee", "tax", "cart",
        "subtotal", "was ", "discount",
    )
    skip_suffixes = (
        "/mo", "/month", " per month", " monthly", " off", " shipping",
        " freight", " delivery", " core", " deposit", " savings", " back",
        " credit", " min", " discount",
    )
    for m in re.finditer(r"(?<![A-Za-z])(?:US\s*)?\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d{1,5}(?:\.\d{1,2})?)", text):
        prefix = text[max(0, m.start() - 36):m.start()].lower()
        suffix = text[m.end():min(len(text), m.end() + 24)].lower()
        if any(skip in prefix for skip in skip_prefixes):
            continue
        if any(suffix.startswith(s) or s in suffix[:16] for s in skip_suffixes):
            continue
        val = _parse_price_float(m.group(1))
        if val is not None:
            out.append(round(val, 2))
            if len(out) >= 6:
                break
    return out


def _fmt_usd(val: float) -> str:
    if abs(val - round(val)) < 0.005:
        return f"${int(round(val)):,}"
    return f"${val:,.2f}"


def _summarize_prices(prices: list[float]) -> str:
    clean = sorted({round(p, 2) for p in prices if isinstance(p, (int, float)) and 1.0 <= p <= 25000.0})
    if not clean:
        return ""
    if len(clean) == 1:
        return _fmt_usd(clean[0])
    # Trim extreme outliers when 3+ data points are present
    if len(clean) >= 3:
        med = clean[len(clean) // 2]
        filtered = [p for p in clean if 0.45 * med <= p <= 2.5 * med]
        if filtered:
            clean = filtered
    lo, hi = clean[0], clean[-1]
    if lo == hi or (hi - lo) / max(lo, 1.0) <= 0.04:
        return _fmt_usd(lo)
    return f"{_fmt_usd(lo)} – {_fmt_usd(hi)}"
