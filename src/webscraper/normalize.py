"""Normalization helpers shared by all site adapters.

Everything here is site-agnostic: text cleanup, price parsing, URL clean-up
and small helpers that make scraped data consistent across sources.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

_WHITESPACE_RE = re.compile(r"\s+")
_INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_NBSP_RE = re.compile(r"[\u00a0\u202f\u2009\u2007]")

_FREE_RE = re.compile(
    r"\b(free|gratis|gratuit|kostenlos|kostenfrei|gratuito)\b", re.IGNORECASE
)

_CURRENCY_CODE_RE = re.compile(
    r"\b("
    "USD|CAD|AUD|NZD|HKD|SGD|EUR|GBP|INR|JPY|BRL|KRW|RUB|TRY|PLN|"
    "CHF|SEK|NOK|DKK|MXN|ZAR|AED|SAR|ILS|CNY|TWD|THB|IDR|MYR|PHP|"
    "VND|CZK|HUF|RON|BGN|HRK|ISK|UAH"
    r")\b"
)

# Longest / most specific prefixes first so "CA$" wins over "A$"/"$".
_MULTI_SYMBOLS: tuple[tuple[str, str], ...] = (
    ("CA $", "CAD"),
    ("CA$", "CAD"),
    ("C $", "CAD"),
    ("C$", "CAD"),
    ("AU$", "AUD"),
    ("NZ$", "NZD"),
    ("HK$", "HKD"),
    ("SG$", "SGD"),
    ("US$", "USD"),
    ("A$", "AUD"),
    ("S$", "SGD"),
    ("R$", "BRL"),
)

_SINGLE_SYMBOLS: tuple[tuple[str, str], ...] = (
    ("£", "GBP"),
    ("€", "EUR"),
    ("₹", "INR"),
    ("¥", "JPY"),
    ("₩", "KRW"),
    ("₽", "RUB"),
    ("₺", "TRY"),
    ("₪", "ILS"),
    ("₫", "VND"),
    ("฿", "THB"),
    ("₱", "PHP"),
)

_NUMBER_RE = re.compile(r"\d(?:[\d.,' ]*\d)?")

_BAD_SCHEMES = ("javascript:", "mailto:", "tel:", "about:", "blob:")


def clean_text(value: Any) -> Optional[str]:
    """Collapse whitespace and strip invisible characters. Returns None if empty."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = " ".join(str(item) for item in value)
    text = str(value)
    text = _INVISIBLE_RE.sub("", text)
    text = _NBSP_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text or None


def detect_currency(text: Optional[str], default_currency: Optional[str] = None) -> Optional[str]:
    """Detect an ISO-4217 currency code from a raw price/location string.

    Ambiguous bare ``$`` resolves to ``default_currency`` when supplied and to
    ``None`` otherwise, so callers can avoid mislabelling e.g. Canadian prices.
    """
    if not text:
        return None
    cleaned = _NBSP_RE.sub(" ", str(text))
    upper = cleaned.upper()

    match = _CURRENCY_CODE_RE.search(upper)
    if match:
        return match.group(1)

    for token, code in _MULTI_SYMBOLS:
        if token in upper:
            return code

    for token, code in _SINGLE_SYMBOLS:
        if token in cleaned:
            return code

    if "ZŁ" in upper:
        return "PLN"

    if "$" in cleaned:
        return default_currency.upper() if default_currency else None

    return default_currency.upper() if default_currency else None


def _parse_numeric(token: str) -> Optional[float]:
    token = token.replace(" ", "").replace("'", "").strip(".,")
    if not token:
        return None
    try:
        if "," in token and "." in token:
            decimal_sep = "," if token.rfind(",") > token.rfind(".") else "."
            thousands_sep = "." if decimal_sep == "," else ","
            token = token.replace(thousands_sep, "").replace(decimal_sep, ".")
        elif "," in token or "." in token:
            sep = "," if "," in token else "."
            parts = token.split(sep)
            if len(parts) > 2:
                if all(len(part) == 3 for part in parts[1:]):
                    token = "".join(parts)
                else:
                    token = "".join(parts[:-1]) + "." + parts[-1]
            else:
                left, right = parts
                # A single separator followed by exactly three digits is treated
                # as a thousands separator ("1,200" / "1.200" -> 1200).
                if len(right) == 3 and left:
                    token = left + right
                else:
                    token = f"{left}.{right}" if right else left
        value = float(token)
    except (ValueError, TypeError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return round(value, 2)


def parse_price(
    raw: Optional[str], default_currency: Optional[str] = None
) -> tuple[Optional[float], Optional[str]]:
    """Parse a raw price string into ``(amount, currency)``.

    Examples:
        "$1,200" -> (1200.0, None)              # ambiguous dollar, no default
        "C$1,200" -> (1200.0, "CAD")
        "1.234,56 €" -> (1234.56, "EUR")
        "Free" -> (0.0, None)
    """
    text = clean_text(raw)
    if not text:
        return None, None

    currency = detect_currency(text, default_currency)

    if _FREE_RE.search(text) and not _NUMBER_RE.search(text):
        return 0.0, None

    match = _NUMBER_RE.search(_NBSP_RE.sub(" ", text))
    if not match:
        return None, None

    amount = _parse_numeric(match.group(0))
    if amount is None:
        return None, None
    return amount, currency


def normalize_url(
    raw: Any,
    base_url: Optional[str] = None,
    *,
    strip_query: bool = False,
    strip_fragment: bool = True,
    remove_params: Iterable[str] = (),
    allow_data: bool = False,
) -> Optional[str]:
    """Resolve and clean a URL extracted from HTML.

    Returns ``None`` for empty values, placeholder links (``#``, javascript:,
    mailto:) and anything that is not http(s) after resolution.
    """
    text = clean_text(raw)
    if not text:
        return None
    text = text.strip().strip("\"'")
    lowered = text.lower()
    if lowered.startswith(_BAD_SCHEMES) or lowered.startswith("about:"):
        return None
    if text.startswith("#"):
        return None
    if lowered.startswith("data:"):
        return text if allow_data else None

    try:
        absolute = urljoin(base_url, text) if base_url else text
        parts = urlsplit(absolute)
    except ValueError:
        return None

    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None

    query = parts.query
    if strip_query:
        query = ""
    elif query:
        drop = {str(param).lower() for param in remove_params}
        if drop:
            pairs = parse_qsl(query, keep_blank_values=True)
            query = urlencode([(k, v) for k, v in pairs if k.lower() not in drop])

    fragment = "" if strip_fragment else parts.fragment
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, query, fragment))


def extract_id_from_url(url: Optional[str], patterns: Iterable[str]) -> Optional[str]:
    """Return the first regex capture group that matches ``url``, if any."""
    if not url:
        return None
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            if match.groups():
                return match.group(1)
            return match.group(0)
    return None


def region_slug(location: Optional[str]) -> str:
    """Turn a human location into a URL-friendly region slug (e.g. ``toronto``)."""
    text = clean_text(location)
    if not text:
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug
