"""Tests for models, requests, results and the listing collector."""

from __future__ import annotations

import pytest

from webscraper.exceptions import ValidationError
from webscraper.models import (
    Listing,
    ListingCollector,
    ScrapeRequest,
    ScrapeResult,
    utc_now_iso,
)


def make_listing(**overrides) -> Listing:
    data = {
        "site": "ebay",
        "title": "Road Bike",
        "url": "https://www.ebay.com/itm/123?hash=abc",
        "price": 1200.0,
        "currency": "USD",
        "price_raw": "US $1,200.00",
        "location": "Toronto, ON",
    }
    data.update(overrides)
    return Listing(**data)


def test_utc_now_iso_format():
    value = utc_now_iso()
    assert value.endswith("Z")
    assert "T" in value


def test_listing_dedupe_key_ignores_query_and_fragment():
    first = make_listing(url="https://www.ebay.com/itm/123?hash=abc#frag")
    second = make_listing(url="https://www.ebay.com/itm/123?hash=xyz")
    third = make_listing(url="https://www.ebay.com/itm/456")
    assert first.dedupe_key() == second.dedupe_key()
    assert first.dedupe_key() != third.dedupe_key()


def test_listing_dedupe_key_hash_fallback():
    first = make_listing(url=None)
    same = make_listing(url=None)
    different = make_listing(url=None, price=50.0)
    assert first.dedupe_key().startswith("hash:")
    assert first.dedupe_key() == same.dedupe_key()
    assert first.dedupe_key() != different.dedupe_key()


def test_listing_to_dict_contains_all_fields():
    data = make_listing(extra={"seller": "abc"}).to_dict()
    for key in (
        "site",
        "title",
        "url",
        "price",
        "currency",
        "price_raw",
        "location",
        "image",
        "listed_at",
        "listing_id",
        "scraped_at",
        "extra",
    ):
        assert key in data
    assert data["site"] == "ebay"
    assert data["extra"] == {"seller": "abc"}


def test_listing_csv_row_formatting():
    listing = Listing(
        site="ebay",
        title="Bike",
        price=12.5,
        extra={"a": 1},
    )
    row = listing.to_csv_row()
    assert list(row) == list(Listing.csv_fields())
    assert row["price"] == "12.5"
    assert row["currency"] == ""
    assert row["extra"] == '{"a": 1}'
    assert make_listing().to_csv_row()["price"] == "1200"
    assert make_listing(price=0.0).to_csv_row()["price"] == "0"


def test_listing_title_is_stripped():
    assert make_listing(title="  Road Bike  ").title == "Road Bike"


def test_collector_dedupes_and_caps():
    collector = ListingCollector(max_items=2)
    first = make_listing(url="https://www.ebay.com/itm/1?hash=a")
    duplicate = make_listing(url="https://www.ebay.com/itm/1?hash=b")
    second = make_listing(url="https://www.ebay.com/itm/2")
    third = make_listing(url="https://www.ebay.com/itm/3")

    assert collector.add(first) is True
    assert collector.add(duplicate) is False
    assert collector.add(second) is True
    assert collector.is_full is True
    assert collector.add(third) is False
    assert len(collector) == 2
    assert collector.items == [first, second]


def test_collector_add_many():
    collector = ListingCollector(max_items=10)
    listings = [
        make_listing(url=f"https://example.com/{index}") for index in range(5)
    ]
    listings.append(make_listing(url="https://example.com/0"))
    assert collector.add_many(listings) == 5
    assert len(collector.items) == 5


def test_scrape_request_validation():
    with pytest.raises(ValidationError):
        ScrapeRequest(site="ebay")
    with pytest.raises(ValidationError):
        ScrapeRequest(site="ebay", query="  ")
    with pytest.raises(ValidationError):
        ScrapeRequest(site="ebay", query="bike", max_items=0)
    with pytest.raises(ValidationError):
        ScrapeRequest(site="ebay", query="bike", max_pages=0)

    request = ScrapeRequest(site="ebay", query="bike")
    assert request.max_items == 50
    assert request.max_pages is None

    url_request = ScrapeRequest(site="ebay", url="https://www.ebay.com/sch/i.html")
    assert url_request.url == "https://www.ebay.com/sch/i.html"


def test_scrape_result_to_dict():
    request = ScrapeRequest(site="ebay", query="bike", max_items=2)
    result = ScrapeResult(
        site="ebay",
        request=request,
        listings=[make_listing()],
        start_url="https://start",
        final_url="https://final",
        pages_visited=2,
        warnings=["warn"],
        duration_seconds=1.23456,
    )
    data = result.to_dict()
    assert data["count"] == 1
    assert data["pages_visited"] == 2
    assert data["warnings"] == ["warn"]
    assert data["duration_seconds"] == 1.235
    assert data["query"] == "bike"
    assert len(data["listings"]) == 1
