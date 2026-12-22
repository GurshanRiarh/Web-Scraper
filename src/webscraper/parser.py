"""Turn HTML cards into normalized ``Listing`` objects using site configs."""

from __future__ import annotations

from typing import Any, Optional, Sequence

from bs4 import Tag
from soupsieve import SelectorSyntaxError

from .config import SiteConfig
from .models import Listing, ListingCollector
from .normalize import clean_text, normalize_url, parse_price
from .selector import extract_field, make_soup, select_cards


def _apply_exclusions(card: Tag, excludes: Sequence[str]) -> None:
    for selector in excludes:
        try:
            nodes = card.select(selector)
        except (SelectorSyntaxError, NotImplementedError):
            continue
        for node in nodes:
            node.decompose()


def parse_card_element(card: Tag, config: SiteConfig, base_url: str) -> Optional[Listing]:
    """Extract a single listing from a card element (a ``Tag``)."""
    _apply_exclusions(card, config.card.exclude_selectors)

    raw: dict[str, Optional[str]] = {}
    for name, spec in config.card.fields.items():
        raw[name] = extract_field(card, spec)

    title = clean_text(raw.get("title"))
    if not title:
        return None

    price_raw = clean_text(raw.get("price"))
    amount, currency = parse_price(price_raw, default_currency=config.default_currency)
    if amount is None:
        currency = None

    rules = config.url_rules
    url = normalize_url(
        raw.get("url"),
        base_url,
        strip_query=rules.strip_query,
        strip_fragment=rules.strip_fragment,
        remove_params=rules.remove_params,
    )
    image = normalize_url(
        raw.get("image"),
        base_url,
        strip_query=False,
        strip_fragment=True,
    )

    return Listing(
        site=config.site,
        title=title,
        url=url,
        price=amount,
        currency=currency,
        price_raw=price_raw,
        location=clean_text(raw.get("location")),
        image=image,
        listed_at=clean_text(raw.get("listed_at")),
    )


def _fragment_root(soup: Any) -> Optional[Tag]:
    """Return the card element of a parsed ``outerHTML`` fragment.

    HTML parsers wrap a single top-level element in ``<html><body>``.  Unwrap
    that boilerplate so ``@self`` selectors see the real card element.
    """
    for container in (soup.body, soup.find()):
        if container is None:
            continue
        children = container.find_all(recursive=False)
        if len(children) == 1:
            return children[0]
        if children and container.name in ("html", "body"):
            return container
    return None


def parse_cards_outer_html(
    outer_htmls: Sequence[str], config: SiteConfig, base_url: str
) -> list[Listing]:
    """Parse card fragments returned by Playwright's ``outerHTML``."""
    listings: list[Listing] = []
    for html in outer_htmls:
        if not html or not html.strip():
            continue
        soup = make_soup(html)
        root = _fragment_root(soup)
        if root is None:
            continue
        listing = parse_card_element(root, config, base_url)
        if listing is not None:
            listings.append(listing)
    return listings


def parse_listings_from_html(
    html: str,
    config: SiteConfig,
    base_url: str,
    *,
    max_items: Optional[int] = None,
) -> list[Listing]:
    """Parse a full HTML document (used for offline debugging and tests)."""
    soup = make_soup(html)
    cards = select_cards(soup, config.card.selectors)
    if not cards:
        return []

    limit = len(cards) if max_items is None else max_items
    collector = ListingCollector(max_items=limit)
    for card in cards:
        if collector.is_full:
            break
        listing = parse_card_element(card, config, base_url)
        if listing is not None:
            collector.add(listing)
    return collector.items
