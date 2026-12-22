"""Offline engine tests using fake Playwright pages."""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from fakes import FakeBrowser, FakePage
from webscraper.config import (
    CardConfig,
    NextButtonConfig,
    PaginationConfig,
    WaitConfig,
    load_builtin_config,
)
from webscraper.exceptions import AccessBlockedError, StructureError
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


def make_adapter(site: str, config, page: FakePage, tmp_path: Path):
    browser = FakeBrowser(page)
    adapter = create_scraper(
        site,
        config=config,
        browser=browser,
        session_dir=tmp_path,
        sleeper=NO_SLEEP,
        rng=random.Random(11),
    )
    return adapter, browser


def ebay_page_function(cards: list[str]):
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


def test_url_pagination_collects_dedupes_and_stops(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    assert len(cards) == 4

    page = FakePage(ebay_page_function(cards))
    adapter, browser = make_adapter("ebay", config, page, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="road bike", max_items=10))

    assert [listing.title for listing in result.listings] == [
        "Trek Domane SL5 Carbon Road Bike",
        "Cannondale Synapse 105 Road Bike",
        "Giant Escape 3 Hybrid Bike",
    ]
    assert [listing.listing_id for listing in result.listings] == [
        "234567890123",
        "234567890124",
        "345678901234",
    ]
    assert [listing.currency for listing in result.listings] == ["USD", "CAD", "USD"]
    assert result.pages_visited == 4
    assert result.final_url.endswith("_pgn=4")
    assert result.warnings == []
    assert len(page.goto_calls) == 4
    assert parse_qs(urlsplit(page.goto_calls[0]).query)["_nkw"] == ["road bike"]
    assert parse_qs(urlsplit(page.goto_calls[1]).query)["_pgn"] == ["2"]
    assert parse_qs(urlsplit(page.goto_calls[3]).query)["_pgn"] == ["4"]
    assert browser.state_files == [None]


def test_url_pagination_respects_max_items(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    page = FakePage(ebay_page_function(cards))
    adapter, _browser = make_adapter("ebay", config, page, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="road bike", max_items=1))

    assert len(result.listings) == 1
    assert result.listings[0].title == "Trek Domane SL5 Carbon Road Bike"
    assert result.pages_visited == 1
    assert len(page.goto_calls) == 1


def test_url_pagination_no_results_marker(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    config = replace(
        config,
        card=replace(config.card, no_results_selectors=("div.no-results",)),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    page = FakePage(
        lambda url: "<html><body><div class='no-results'>0 results</div></body></html>"
    )
    adapter, _browser = make_adapter("ebay", config, page, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="nothing"))

    assert result.listings == []
    assert result.pages_visited == 1
    assert any("No listings were extracted" in warning for warning in result.warnings)


def test_scroll_pagination_loads_more_results(fixture_html, tmp_path):
    config = load_builtin_config("facebook_marketplace")
    cards = cards_from_html(fixture_html("facebook_marketplace.html"), config.card.selectors)
    assert len(cards) == 3

    state = {"count": 1}

    def html_for(url: str) -> str:
        return (
            "<html><body><div role='main'>"
            + "".join(cards[: state["count"]])
            + "</div></body></html>"
        )

    page = FakePage(html_for)

    def on_scroll(current_page: FakePage) -> None:
        if current_page.scroll_calls == 1:
            state["count"] = 2
            current_page.html = html_for(current_page.url)
        elif current_page.scroll_calls == 2:
            state["count"] = 3
            current_page.html = html_for(current_page.url)

    page.on_scroll = on_scroll
    (tmp_path / "facebook_marketplace.json").write_text("{}", encoding="utf-8")
    adapter, browser = make_adapter("facebook_marketplace", config, page, tmp_path)

    result = adapter.scrape(
        ScrapeRequest(
            site="facebook_marketplace",
            query="bike",
            location="toronto",
            max_items=10,
        )
    )

    assert [listing.title for listing in result.listings] == [
        "2019 Honda Civic LX",
        "Trek Marlin 5 Mountain Bike",
        "Moving Boxes - Assorted Sizes",
    ]
    assert [listing.listing_id for listing in result.listings] == [
        "111111111111",
        "222222222222",
        "333333333333",
    ]
    assert page.scroll_calls == 5
    assert result.pages_visited == 6
    assert result.warnings == []
    assert browser.state_files == [tmp_path / "facebook_marketplace.json"]
    assert page.goto_calls == [
        "https://www.facebook.com/marketplace/toronto/search?query=bike"
    ]


def test_missing_login_session_adds_warning(fixture_html, tmp_path):
    config = load_builtin_config("facebook_marketplace")
    config = replace(config, pagination=PaginationConfig(strategy="none", max_pages=1))
    cards = cards_from_html(fixture_html("facebook_marketplace.html"), config.card.selectors)
    page = FakePage(
        lambda url: "<html><body><div role='main'>" + cards[0] + "</div></body></html>"
    )
    adapter, browser = make_adapter("facebook_marketplace", config, page, tmp_path)

    result = adapter.scrape(
        ScrapeRequest(
            site="facebook_marketplace",
            query="bike",
            location="toronto",
            max_items=5,
        )
    )

    assert len(result.listings) == 1
    assert browser.state_files == [tmp_path / "facebook_marketplace.json"]
    assert len(result.warnings) == 1
    assert "No saved session found" in result.warnings[0]


def test_click_pagination(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    page_one = "https://www.ebay.com/sch/i.html?_nkw=bike&_ipg=60"
    page_two = "https://www.ebay.com/sch/i.html?_nkw=bike&_ipg=60&_pgn=2"
    pages = {
        page_one: (
            "<html><body><ul>"
            + cards[1]
            + cards[2]
            + f'<li><a class="next" href="{page_two}">Next</a></li>'
            + "</ul></body></html>"
        ),
        page_two: (
            "<html><body><ul>" + cards[2] + cards[3] + "</ul></body></html>"
        ),
    }
    page = FakePage(lambda url: pages.get(url, ""))

    def click_next() -> None:
        page.url = page_two
        page.html = pages[page_two]

    page.click_handlers["a.next"] = click_next
    config = replace(
        config,
        pagination=PaginationConfig(
            strategy="click",
            max_pages=3,
            empty_pages_to_stop=2,
            next=NextButtonConfig(selectors=("a.next",)),
        ),
    )
    adapter, _browser = make_adapter("ebay", config, page, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="bike", max_items=10))

    assert [listing.title for listing in result.listings] == [
        "Trek Domane SL5 Carbon Road Bike",
        "Cannondale Synapse 105 Road Bike",
        "Giant Escape 3 Hybrid Bike",
    ]
    assert result.pages_visited == 2
    assert len(page.goto_calls) == 1
    assert page.url == page_two


def test_click_pagination_stops_on_disabled_next(fixture_html, tmp_path):
    config = load_builtin_config("ebay")
    cards = cards_from_html(fixture_html("ebay.html"), config.card.selectors)
    page_one = "https://www.ebay.com/sch/i.html?_nkw=bike&_ipg=60"
    html = (
        "<html><body><ul>"
        + cards[1]
        + cards[2]
        + '<li><a class="next" aria-disabled="true" href="#">Next</a></li>'
        + "</ul></body></html>"
    )
    page = FakePage(lambda url: html)
    clicked = {"count": 0}
    page.click_handlers["a.next"] = lambda: clicked.__setitem__("count", clicked["count"] + 1)
    config = replace(
        config,
        pagination=PaginationConfig(
            strategy="click",
            max_pages=5,
            empty_pages_to_stop=2,
            next=NextButtonConfig(selectors=("a.next",)),
        ),
    )
    adapter, _browser = make_adapter("ebay", config, page, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="bike", max_items=10))

    assert len(result.listings) == 2
    assert result.pages_visited == 1
    assert clicked["count"] == 0
    assert page.url == page_one


def test_blocker_raises_access_blocked(tmp_path):
    config = load_builtin_config("ebay")
    config = replace(
        config,
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    page = FakePage(
        lambda url: (
            "<html><body><iframe src='https://captcha.example.com/captcha'></iframe>"
            "</body></html>"
        )
    )
    adapter, _browser = make_adapter("ebay", config, page, tmp_path)

    with pytest.raises(AccessBlockedError, match="CAPTCHA"):
        adapter.scrape(ScrapeRequest(site="ebay", query="bike"))


def test_missing_cards_raises_structure_error(tmp_path):
    config = load_builtin_config("ebay")
    config = replace(
        config,
        pagination=PaginationConfig(strategy="none", max_pages=1),
        wait=WaitConfig(card_timeout_ms=120, settle_ms=0, poll_ms=20),
    )
    page = FakePage(lambda url: "<html><body><p>Nothing here</p></body></html>")
    adapter, _browser = make_adapter("ebay", config, page, tmp_path)

    with pytest.raises(StructureError, match="No listing cards appeared"):
        adapter.scrape(ScrapeRequest(site="ebay", query="bike"))


def test_custom_card_config_with_no_fields_other_than_title(tmp_path):
    config = replace(
        load_builtin_config("ebay"),
        card=CardConfig(
            selectors=("li.custom",),
            fields={"title": load_builtin_config("ebay").card.fields["title"]},
        ),
        pagination=PaginationConfig(strategy="none", max_pages=1),
    )
    html = """
    <ul>
      <li class="custom"><div class="s-item__title">Custom Bike</div></li>
    </ul>
    """
    page = FakePage(lambda url: html)
    adapter, _browser = make_adapter("ebay", config, page, tmp_path)

    result = adapter.scrape(ScrapeRequest(site="ebay", query="bike"))

    assert len(result.listings) == 1
    assert result.listings[0].title == "Custom Bike"
    assert result.listings[0].url is None
