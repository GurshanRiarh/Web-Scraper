"""Tests for normalization helpers."""

from __future__ import annotations

import pytest

from webscraper.normalize import (
    clean_text,
    detect_currency,
    extract_id_from_url,
    normalize_url,
    parse_price,
    region_slug,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("  hello   world  ", "hello world"),
        ("hello\u00a0world", "hello world"),
        ("zero\u200bwidth", "zerowidth"),
        ("\n\t spaced \n", "spaced"),
        ("", None),
        ("   ", None),
        (None, None),
        (["a", "b"], "a b"),
    ],
)
def test_clean_text(raw, expected):
    assert clean_text(raw) == expected


@pytest.mark.parametrize(
    "raw,default,expected",
    [
        ("$1,200", None, (1200.0, None)),
        ("$1,200", "USD", (1200.0, "USD")),
        ("US$1,250.00", None, (1250.0, "USD")),
        ("C$1,200", "USD", (1200.0, "CAD")),
        ("CA$1,450.50", None, (1450.5, "CAD")),
        ("C $1,500.00", "USD", (1500.0, "CAD")),
        ("A$99", None, (99.0, "AUD")),
        ("1.234,56 €", None, (1234.56, "EUR")),
        ("1.234.567,89 €", None, (1234567.89, "EUR")),
        ("£1,299", None, (1299.0, "GBP")),
        ("₹ 45,000", None, (45000.0, "INR")),
        ("1 200", None, (1200.0, None)),
        ("$1,200 - $1,500", None, (1200.0, None)),
        ("USD 75", None, (75.0, "USD")),
        ("75 CAD", None, (75.0, "CAD")),
        ("1.200", None, (1200.0, None)),
        ("12,50", None, (12.5, None)),
        ("1,234,567.89", None, (1234567.89, None)),
        ("Free", "USD", (0.0, None)),
        ("FREE", None, (0.0, None)),
        ("Gratis", None, (0.0, None)),
        ("Contact for price", "USD", (None, None)),
        ("N/A", None, (None, None)),
        ("", None, (None, None)),
        (None, None, (None, None)),
        ("  ", "EUR", (None, None)),
    ],
)
def test_parse_price(raw, default, expected):
    assert parse_price(raw, default_currency=default) == expected


@pytest.mark.parametrize(
    "raw,default,expected",
    [
        ("$100", None, None),
        ("$100", "cad", "CAD"),
        ("C$100", "USD", "CAD"),
        ("€50", None, "EUR"),
        ("£50", None, "GBP"),
        ("50 GBP", None, "GBP"),
        ("₹500", None, "INR"),
        ("R$ 50", None, "BRL"),
        ("zł 100", None, "PLN"),
        ("", None, None),
        (None, None, None),
    ],
)
def test_detect_currency(raw, default, expected):
    assert detect_currency(raw, default_currency=default) == expected


@pytest.mark.parametrize(
    "raw,base,kwargs,expected",
    [
        (
            "/marketplace/item/1/?ref=x",
            "https://www.facebook.com/marketplace/toronto/search?query=bike",
            {"strip_query": True},
            "https://www.facebook.com/marketplace/item/1/",
        ),
        (
            "https://www.ebay.com/itm/123?hash=abc#frag",
            None,
            {"strip_query": True},
            "https://www.ebay.com/itm/123",
        ),
        (
            "//cdn.example.com/a.jpg",
            "https://example.com/page",
            {},
            "https://cdn.example.com/a.jpg",
        ),
        (
            "http://example.com/a?utm_source=x&keep=1",
            None,
            {"remove_params": ["utm_source"]},
            "http://example.com/a?keep=1",
        ),
        (
            "https://example.com/a#section",
            None,
            {"strip_fragment": False},
            "https://example.com/a#section",
        ),
        ("javascript:void(0)", None, {}, None),
        ("#", None, {}, None),
        ("", None, {}, None),
        (None, None, {}, None),
        ("mailto:someone@example.com", None, {}, None),
        ("relative/path.html", None, {}, None),
    ],
)
def test_normalize_url(raw, base, kwargs, expected):
    assert normalize_url(raw, base, **kwargs) == expected


def test_normalize_url_data_allowed():
    data_uri = "data:image/png;base64,AAAA"
    assert normalize_url(data_uri) is None
    assert normalize_url(data_uri, allow_data=True) == data_uri


def test_extract_id_from_url():
    assert (
        extract_id_from_url(
            "https://www.facebook.com/marketplace/item/123/?ref=x",
            [r"/marketplace/item/(\d+)"],
        )
        == "123"
    )
    assert (
        extract_id_from_url("https://www.ebay.com/itm/123456789012", [r"/itm/(\d+)"])
        == "123456789012"
    )
    assert extract_id_from_url("https://example.com", [r"/item/(\d+)"]) is None
    assert extract_id_from_url(None, [r"/item/(\d+)"]) is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("San Francisco", "san-francisco"),
        ("  Toronto, ON ", "toronto-on"),
        ("SFBay", "sfbay"),
        ("!!!", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_region_slug(raw, expected):
    assert region_slug(raw) == expected
