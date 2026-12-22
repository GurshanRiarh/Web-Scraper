"""Offline HTTP engine tests using FakeFetcher (no network or browser)."""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path

import pytest

from fakes import FakeFetcher, make_response
from webscraper.config import (
    CardConfig,
    NextButtonConfig,
    PaginationConfig,
    load_builtin_config,
)
from webscraper.exceptions import AccessBlockedError, NavigationError, StructureError
from webscraper.http_client import HttpSettings
from webscraper.models import ScrapeRequest
from webscraper.selector import make_soup
from webscraper.sites.registry import create_scraper

NO_SLEEP = lambda seconds: None  # noqa: E731


def cards_from_html(html: str, selectors: tuple[str, ...]) -> list[str]:
    soup = make_soup(html)
    cards: list[str] = []
    seen: set[str] = set()
    for selector in selectors:
        for node in soup.select(selector):
            html_card = str(node)
            if html_card in seen:
                continue
            seen.add(html_card)
            cards.append(html_card)
    return cards


def make_adapter(site: str, config, fetcher: FakeFetcher, tmp_path: Path, **kwargs):
    return create_scraper(
        site,
        config=config,
        http_settings=HttpSettings(save_session=True),
        fetcher=fetcher,
        session_dir=tmp_path,
        sleeper=kwargs.pop("sleeper", NO_SLEEP),
        rng=kwargs.pop("rng", random.Random(11)),
        **kwargs,
    )


def ebay_page_function(cards: list[str]):
    from urllib.parse import parse_qs, urlsplit

    def html_for(url: str) -> str:
        pgn = int(parse_qs(urlsplit(url).query).get("_pgn", ["1"])[0])
        if pgn == 1:
            selected = [cards[0], cards[1], cards[2]]
        else:
            selected = [cards[2], cards[3]]
        return (
            "<html><body><ul class='srp-results'>"
            + "".join(selected)
            + "</ul></body></html>"
        )

    return html_for


def _ebay_with_pages(cards: list[str], tmp_path: Path, *, strategy: str = "url"):
    config = load_builtin_config("ebay")
    fetcher = FakeFetcher(responder=lambda url, referer, warmup: ebay_page_function(cards)(url))
    adapter = make_adapter("ebay", config, fetcher, tmp_path)
    return adapter, fetcher


def test_url_pagination_collects_dedupes_and_stops(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    assert len(cards) == 4

    adapter, fetcher = _ebay_with_pages(cards, tmp_path)
    result = adapter.scrape(ScrapeRequest(site="ebay", query="road bike", max_items=10))

    assert [listing.title for listing in result.listings] == [
        "Giant Escape 3 Hybrid Bike",
        "Trek Domane SL5 Carbon Road Bike",
        "Cannondale Synapse 105 Road Bike",
    ]
    assert [listing.listing_id for listing in result.listings] == [
        "345678901234",
        "234567890123",
        "234567890124",
    ]
    assert [listing.currency for listing in result.listings] == ["CAD", "CAD", "CAD"]
    assert result.pages_visited == 4
    assert result.final_url.endswith("_pgn=4")
    assert result.warnings == []

    urls = [call.url for call in fetcher.calls]
    assert len(urls) == 4
    assert urls[0].startswith("https://www.ebay.ca/sch/i.html?")
    assert "_nkw=road+bike" in urls[0]
    assert "_pgn=2" in urls[1]
    assert "_pgn=4" in urls[3]
    assert [call.referer for call in fetcher.calls] == [None, urls[0], urls[1], urls[2]]
    assert all(call.warmup_url == "https://www.ebay.ca/" for call in fetcher.calls)


def test_url_pagination_respects_max_items(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    adapter, fetcher = _ebay_with_pages(cards, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="road bike", max_items=1))

    assert len(result.listings) == 1
    assert result.listings[0].title == "Giant Escape 3 Hybrid Bike"
    assert result.pages_visited == 1
    assert len(fetcher.calls) == 1


def test_url_pagination_respects_max_pages_override(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    adapter, fetcher = _ebay_with_pages(cards, tmp_path)

    result = adapter.scrape(
        ScrapeRequest(site="ebay", query="road bike", max_items=50, max_pages=1)
    )

    assert result.pages_visited == 1
    assert len(fetcher.calls) == 1
    assert len(result.listings) == 2


def test_no_results_marker_returns_empty_without_structure_error(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    fetcher = FakeFetcher(default="<html><body><div class='srp-controls__count-heading'>0 results</div></body></html>")
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="nothing"))

    assert result.listings == []
    assert result.pages_visited == 1
    assert result.warnings == []


def test_retry_after_is_honoured_for_503(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    start_url = "https://www.ebay.ca/sch/i.html?_nkw=road+bike&_ipg=60"
    card_html = (
        '<li class="s-card"><a class="s-card__link" href="https://www.ebay.ca/itm/123456789012">'
        '<div class="s-card__title">Retry Bike</div></a><span class="s-card__price">$100</span></li>'
    )
    fetcher = FakeFetcher(
        pages={
            start_url: [
                make_response("busy", status_code=503, headers={"retry-after": "1.5"}),
                f"<html><body><ul>{card_html}</ul></body></html>",
            ]
        }
    )
    sleeps: list[float] = []
    adapter = make_adapter("ebay", config, fetcher, tmp_path, sleeper=sleeps.append)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="road bike"))

    assert [listing.title for listing in result.listings] == ["Retry Bike"]
    assert sleeps == [1.5]
    assert len(fetcher.calls) == 2


def test_http_403_raises_access_blocked_without_retry(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    fetcher = FakeFetcher(default=make_response("blocked", status_code=403))
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    with pytest.raises(AccessBlockedError, match="HTTP 403"):
        adapter.scrape(ScrapeRequest(site="ebay", query="bike"))
    assert len(fetcher.calls) == 1


def test_http_500_retries_then_raises_navigation_error(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    fetcher = FakeFetcher(default=make_response("oops", status_code=500))
    sleeps: list[float] = []
    adapter = make_adapter("ebay", config, fetcher, tmp_path, sleeper=sleeps.append)

    with pytest.raises(NavigationError, match="HTTP 500"):
        adapter.scrape(ScrapeRequest(site="ebay", query="bike"))
    assert len(fetcher.calls) == 3
    assert sleeps == [2.0, 4.0]


def test_network_exception_is_retried(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    card_html = (
        '<li class="s-card"><a class="s-card__link" href="https://www.ebay.ca/itm/123">'
        '<div class="s-card__title">Network Bike</div></a></li>'
    )
    url = "https://www.ebay.ca/sch/i.html?_nkw=bike&_ipg=60"
    fetcher = FakeFetcher(
        pages={
            url: [
                NavigationError("connection reset"),
                f"<html><body><ul>{card_html}</ul></body></html>",
            ]
        }
    )
    sleeps: list[float] = []
    adapter = make_adapter("ebay", config, fetcher, tmp_path, sleeper=sleeps.append)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="bike"))

    assert [listing.title for listing in result.listings] == ["Network Bike"]
    assert sleeps == [2.0]
    assert len(fetcher.calls) == 2


def test_blocker_selector_raises_access_blocked(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    fetcher = FakeFetcher(
        default=(
            "<html><body><iframe src='https://captcha.example.com/captcha'></iframe>"
            "</body></html>"
        )
    )
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    with pytest.raises(AccessBlockedError, match="CAPTCHA"):
        adapter.scrape(ScrapeRequest(site="ebay", query="bike"))


def test_blocker_title_challenge_raises_access_blocked(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    fetcher = FakeFetcher(
        default="<html><head><title>Pardon Our Interruption</title></head><body>x</body></html>"
    )
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    with pytest.raises(AccessBlockedError, match="anti-bot challenge"):
        adapter.scrape(ScrapeRequest(site="ebay", query="bike"))


def test_missing_cards_raises_structure_error(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    fetcher = FakeFetcher(default="<html><body><p>Nothing here</p></body></html>")
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    with pytest.raises(StructureError, match="No listing cards found"):
        adapter.scrape(ScrapeRequest(site="ebay", query="bike"))


def test_next_link_pagination(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    page_one = "https://www.ebay.ca/sch/i.html?_nkw=bike&_ipg=60"
    page_two = "https://www.ebay.ca/sch/i.html?_nkw=bike&_ipg=60&_pgn=2"
    pages = {
        page_one: (
            "<html><body><ul>"
            + cards[1]
            + cards[2]
            + f'<li><a class="next" href="{page_two}">Next</a></li>'
            + "</ul></body></html>"
        ),
        page_two: "<html><body><ul>" + cards[2] + cards[3] + "</ul></body></html>",
    }
    fetcher = FakeFetcher(pages=pages)
    config = replace(
        config,
        pagination=PaginationConfig(
            strategy="next",
            max_pages=3,
            empty_pages_to_stop=2,
            next=NextButtonConfig(selectors=("a.next",)),
        ),
    )
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="bike", max_items=10))

    assert [listing.title for listing in result.listings] == [
        "Trek Domane SL5 Carbon Road Bike",
        "Cannondale Synapse 105 Road Bike",
    ]
    assert result.pages_visited == 2
    assert result.final_url == page_two
    assert [call.url for call in fetcher.calls] == [page_one, page_two]
    assert fetcher.calls[1].referer == page_one


@pytest.mark.parametrize(
    "next_markup",
    [
        '<a class="next" aria-disabled="true" href="https://www.ebay.ca/sch/i.html?_nkw=bike&_pgn=2">Next</a>',
        '<a class="next disabled" href="https://www.ebay.ca/sch/i.html?_nkw=bike&_pgn=2">Next</a>',
        '<li class="disabled"><a class="next" href="https://www.ebay.ca/sch/i.html?_nkw=bike&_pgn=2">Next</a></li>',
    ],
)
def test_next_link_pagination_stops_when_disabled(fixture_html, tmp_path, next_markup):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    html = "<html><body><ul>" + cards[1] + cards[2] + next_markup + "</ul></body></html>"
    fetcher = FakeFetcher(default=html)
    config = replace(
        config,
        pagination=PaginationConfig(
            strategy="next",
            max_pages=5,
            empty_pages_to_stop=2,
            next=NextButtonConfig(selectors=("a.next",), disabled_class_fragment="disabled"),
        ),
    )
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="bike", max_items=10))

    assert [listing.title for listing in result.listings] == ["Trek Domane SL5 Carbon Road Bike"]
    assert result.pages_visited == 1
    assert len(fetcher.calls) == 1


def test_on_listing_callback_is_called_for_processed_listings(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    adapter, _fetcher = _ebay_with_pages(cards, tmp_path)
    seen: list[str] = []

    result = adapter.scrape(
        ScrapeRequest(site="ebay", query="road bike", max_items=10),
        on_listing=lambda listing: seen.append(listing.title),
    )

    assert len(result.listings) == 3
    assert "Shop on eBay" not in seen
    assert set(seen) == {listing.title for listing in result.listings}
    assert seen.count("Trek Domane SL5 Carbon Road Bike") >= 2


def test_missing_login_session_adds_warning(tmp_path):
    config = load_builtin_config("facebook_marketplace")
    config = replace(
        config,
        session=replace(config.session, requires_login=True),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    card_html = (
        '<a href="/marketplace/item/123/?ref=search">'
        '<img src="https://img.example/1.jpg" alt="">'
        '<span aria-hidden="true"><span dir="auto">Login Bike</span></span>'
        '<span dir="auto">C$100</span>'
        '<span dir="auto">Toronto, ON</span>'
        '</a>'
    )
    fetcher = FakeFetcher(default=f"<html><body><div role='main'>{card_html}</div></body></html>")
    adapter = make_adapter("facebook_marketplace", config, fetcher, tmp_path)

    result = adapter.scrape(
        ScrapeRequest(site="facebook_marketplace", query="bike", location="toronto", max_items=5)
    )

    assert len(result.listings) == 1
    assert len(result.warnings) == 1
    assert "No saved session found" in result.warnings[0]


def test_existing_login_session_suppresses_warning(tmp_path):
    config = load_builtin_config("facebook_marketplace")
    config = replace(
        config,
        session=replace(config.session, requires_login=True),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    (tmp_path / "facebook_marketplace.json").write_text(
        '{"cookies": []}', encoding="utf-8"
    )
    card_html = (
        '<a href="/marketplace/item/321/">'
        '<span aria-hidden="true"><span dir="auto">Session Bike</span></span>'
        '<span aria-hidden="true"><span dir="auto">$50</span></span>'
        '<span aria-hidden="true"><span dir="auto">Toronto, ON</span></span>'
        '</a>'
    )
    fetcher = FakeFetcher(default=f"<html><body>{card_html}</body></html>")
    adapter = make_adapter("facebook_marketplace", config, fetcher, tmp_path)

    result = adapter.scrape(
        ScrapeRequest(site="facebook_marketplace", query="bike", location="toronto")
    )

    assert len(result.listings) == 1
    assert result.warnings == []


def test_custom_card_config_with_no_fields_other_than_title(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        card=CardConfig(
            selectors=("li.custom",),
            fields={"title": load_builtin_config("ebay").card.fields["title"]},
        ),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    fetcher = FakeFetcher(
        default="<html><body><ul><li class='custom'><div class='s-card__title'>Custom Bike</div></li></ul></body></html>"
    )
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="bike"))

    assert len(result.listings) == 1
    assert result.listings[0].title == "Custom Bike"
    assert result.listings[0].url is None


def test_adapter_restores_injected_fetcher_between_scrapes(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    card_html = (
        '<li class="s-card"><a class="s-card__link" href="https://www.ebay.ca/itm/1">'
        '<div class="s-card__title">Bike</div></a></li>'
    )
    fetcher = FakeFetcher(default=f"<html><body><ul>{card_html}</ul></body></html>")
    adapter = make_adapter("ebay", config, fetcher, tmp_path)

    adapter.scrape(ScrapeRequest(site="ebay", query="bike"))
    adapter.scrape(ScrapeRequest(site="ebay", query="bike"))

    assert adapter.fetcher is fetcher
    assert len(fetcher.calls) == 2
