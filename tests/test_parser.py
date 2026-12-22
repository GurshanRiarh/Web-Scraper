"""Tests for parsing listings from site fixtures and card fragments."""

from __future__ import annotations

from dataclasses import replace

from bs4 import BeautifulSoup

from webscraper.config import load_builtin_config
from webscraper.parser import parse_cards_outer_html, parse_listings_from_html
from webscraper.selector import FieldSpec, make_soup, select_cards


def test_parse_ebay_fixture(fixture_html):
    config = load_builtin_config("ebay")
    html = fixture_html("ebay.html")
    base = "https://www.ebay.ca/sch/i.html?_nkw=road+bike"
    listings = parse_listings_from_html(html, config, base)

    assert len(listings) == 4

    first = listings[0]
    assert first.site == "ebay"
    assert first.title == "Giant Escape 3 Hybrid Bike"
    assert first.price == 450.0
    assert first.currency == "CAD"
    assert first.price_raw == "$450.00"
    assert first.location == "Used · Toronto, ON"
    assert first.url == "https://www.ebay.com/itm/345678901234"
    assert first.image == "https://i.ebayimg.com/images/g/ddd/s-l500.jpg"

    second = listings[1]
    assert second.title == "Shop on eBay"
    assert second.price == 20.0
    assert second.currency == "CAD"
    assert second.location is None
    assert second.url == "https://www.ebay.com/itm/123456789012"
    assert second.image == "https://i.ebayimg.com/images/g/aaa/s-l225.jpg"

    third = listings[2]
    assert third.title == "Trek Domane SL5 Carbon Road Bike"
    assert third.price == 1250.0
    assert third.currency == "CAD"
    assert third.price_raw == "US $1,250.00"
    assert third.location == "from Canada"
    assert third.url == "https://www.ebay.com/itm/234567890123"
    assert third.image == "https://i.ebayimg.com/images/g/bbb/s-l225.jpg"
    assert third.listed_at == "2d left"

    fourth = listings[3]
    assert fourth.title == "Cannondale Synapse 105 Road Bike"
    assert fourth.price == 1500.0
    assert fourth.currency == "CAD"
    assert fourth.price_raw == "C $1,500.00"
    assert fourth.location == "Toronto, ON"
    assert fourth.url == "https://www.ebay.ca/itm/234567890124"
    assert fourth.image == "https://i.ebayimg.com/images/g/ccc/s-l225.jpg"


def test_parse_craigslist_fixture(fixture_html):
    config = load_builtin_config("craigslist")
    html = fixture_html("craigslist.html")
    base = "https://sfbay.craigslist.org/search/sss?query=road+bike"
    listings = parse_listings_from_html(html, config, base)

    assert [listing.title for listing in listings] == [
        "Trek Domane AL 2 Road Bike",
        "Giant Escape 2 Hybrid Bike",
        "Specialized Alibi City Bike",
    ]
    first, second, third = listings
    assert first.price == 900.0
    assert first.currency is None
    assert first.price_raw == "$900"
    assert first.location == "Mountain View"
    assert first.url == (
        "https://sfbay.craigslist.org/pen/bik/d/mountain-view-trek-domane/7712345678.html"
    )
    assert first.image == "https://images.craigslist.org/00abc123_600x450.jpg"

    assert second.url == (
        "https://sfbay.craigslist.org/sfc/bik/d/san-francisco-giant-escape/7712345679.html"
    )
    assert second.price == 350.0
    assert second.location == "San Francisco"

    assert third.price == 1200.0
    assert third.location == "Oakland"


def test_parse_craigslist_legacy_layout_uses_fallback_selector(fixture_html):
    config = load_builtin_config("craigslist")
    html = fixture_html("craigslist_legacy.html")
    base = "https://sfbay.craigslist.org/search/sss?query=road+bike"
    listings = parse_listings_from_html(html, config, base)

    assert len(listings) == 2
    first, second = listings
    assert first.title == "Vintage Steel Road Bike"
    assert first.price == 125.0
    assert first.location == "(Berkeley)"
    assert first.listed_at == "2026-12-20T09:30:00-0800"
    assert first.image is None
    assert second.title == "Cervelo R3 Road Bike"
    assert second.price == 2300.0
    assert second.location == "(Palo Alto)"


def test_parse_facebook_fixture(fixture_html):
    config = load_builtin_config("facebook_marketplace")
    html = fixture_html("facebook_marketplace.html")
    base = "https://www.facebook.com/marketplace/toronto/search?query=bike"
    listings = parse_listings_from_html(html, config, base)

    assert len(listings) == 3
    first, second, third = listings

    assert first.title == "2019 Honda Civic LX"
    assert first.price == 1200.0
    assert first.currency == "CAD"
    assert first.price_raw == "C$1,200"
    assert first.location == "Toronto, ON"
    assert first.url == "https://www.facebook.com/marketplace/item/111111111111/"
    assert first.image == (
        "https://scontent.xx.fbcdn.net/v/t45.5328-4/111.jpg?stp=crop&oh=abc"
    )
    assert first.listed_at == "Listed 2 hours ago"

    assert second.title == "Trek Marlin 5 Mountain Bike"
    assert second.price == 350.0
    assert second.currency is None
    assert second.location == "Vancouver, BC"
    assert second.url == "https://www.facebook.com/marketplace/item/222222222222/"
    assert second.image == (
        "https://scontent.xx.fbcdn.net/v/t45.5328-4/222.jpg?stp=crop"
    )

    assert third.title == "Moving Boxes - Assorted Sizes"
    assert third.price == 0.0
    assert third.currency is None
    assert third.price_raw == "Free"
    assert third.location == "Ottawa, ON"
    assert third.url == "https://www.facebook.com/marketplace/item/333333333333/"


def test_parse_max_items_and_zero(fixture_html):
    config = load_builtin_config("ebay")
    html = fixture_html("ebay.html")
    base = "https://www.ebay.com/sch/i.html"
    assert len(parse_listings_from_html(html, config, base, max_items=2)) == 2
    assert parse_listings_from_html(html, config, base, max_items=0) == []


def test_parse_skips_cards_without_title():
    config = load_builtin_config("ebay")
    html = """
    <ul>
      <li class="s-item">
        <a class="s-item__link" href="https://www.ebay.com/itm/1"><span class="s-item__price">$5</span></a>
      </li>
      <li class="s-item">
        <a class="s-item__link" href="https://www.ebay.com/itm/2">
          <div class="s-item__title">Valid Bike</div>
        </a>
        <span class="s-item__price">$10</span>
      </li>
    </ul>
    """
    listings = parse_listings_from_html(html, config, "https://www.ebay.com/sch/i.html")
    assert [listing.title for listing in listings] == ["Valid Bike"]


def test_parse_dedupes_duplicate_cards(fixture_html):
    config = load_builtin_config("craigslist")
    html = fixture_html("craigslist.html")
    cards = select_cards(make_soup(html), config.card.selectors)
    first_card_html = str(cards[0])
    duplicated_html = f"<ul>{first_card_html}{first_card_html}</ul>"
    listings = parse_listings_from_html(
        duplicated_html, config, "https://sfbay.craigslist.org/search/sss"
    )
    assert len(listings) == 1


def test_parse_cards_outer_html_unwraps_fragment_root():
    config = load_builtin_config("ebay")
    config = replace(
        config,
        card=replace(
            config.card,
            fields={
                "title": FieldSpec(selectors=["@self::attr(data-title)"]),
                "url": FieldSpec(selectors=["@self::attr(href)"]),
                "price": FieldSpec(selectors=["@self::attr(data-price)"]),
            },
        ),
    )
    html = '<a href="/itm/42" data-title="Fragment Bike" data-price="$99.00">x</a>'
    listings = parse_cards_outer_html([html], config, "https://www.ebay.com/sch/i.html")

    assert len(listings) == 1
    assert listings[0].title == "Fragment Bike"
    assert listings[0].url == "https://www.ebay.com/itm/42"
    assert listings[0].price == 99.0


def test_parse_cards_outer_html_with_fb_anchor_root(fixture_html):
    config = load_builtin_config("facebook_marketplace")
    soup = BeautifulSoup(fixture_html("facebook_marketplace.html"), "lxml")
    anchor_html = soup.select_one("a[href*='/marketplace/item/']").decode()
    listings = parse_cards_outer_html(
        [anchor_html],
        config,
        "https://www.facebook.com/marketplace/toronto/search?query=bike",
    )
    assert len(listings) == 1
    listing = listings[0]
    assert listing.title == "2019 Honda Civic LX"
    assert listing.url == "https://www.facebook.com/marketplace/item/111111111111/"
    assert listing.price == 1200.0


def test_parse_cards_outer_html_with_ebay_item(fixture_html):
    config = load_builtin_config("ebay")
    soup = BeautifulSoup(fixture_html("ebay.html"), "lxml")
    item_html = soup.select_one("li.s-card").decode()
    listings = parse_cards_outer_html(
        [item_html], config, "https://www.ebay.com/sch/i.html?_nkw=bike"
    )
    assert len(listings) == 1
    assert listings[0].title == "Giant Escape 3 Hybrid Bike"
    assert listings[0].url == "https://www.ebay.com/itm/345678901234"


def test_parse_empty_html_returns_empty(fixture_html):
    config = load_builtin_config("ebay")
    assert parse_listings_from_html("<html><body></body></html>", config, "https://ebay.com") == []
