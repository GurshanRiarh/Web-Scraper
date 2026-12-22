"""Tests for site configuration parsing and validation."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from webscraper.config import (
    available_builtin_configs,
    load_builtin_config,
    load_site_config,
    site_config_from_mapping,
)
from webscraper.exceptions import ConfigError


def minimal_config_dict() -> dict:
    return {
        "site": "example",
        "display_name": "Example Site",
        "base_url": "https://example.com",
        "search_url_template": "https://example.com/search?q={query}",
        "extract": {
            "card": {
                "selectors": ["li.card"],
                "fields": {
                    "title": {"selectors": [".title"]},
                    "url": {"selectors": ["a::attr(href)"]},
                },
            }
        },
    }


def mutated(mutator):
    data = copy.deepcopy(minimal_config_dict())
    mutator(data)
    return data


def test_minimal_config_defaults():
    config = site_config_from_mapping(minimal_config_dict())
    assert config.site == "example"
    assert config.display_name == "Example Site"
    assert config.default_currency is None
    assert config.per_page is None
    assert config.wait.card_timeout_ms == 15000
    assert config.pagination.strategy == "none"
    assert config.pagination.max_pages == 1
    assert config.pagination.empty_pages_to_stop == 2
    assert config.url_rules.strip_query is False
    assert config.url_rules.strip_fragment is True
    assert config.session.requires_login is False
    assert config.session.state_file == "sessions/example.json"
    assert config.blockers == ()
    assert config.card.fields["title"].selectors == (".title",)
    assert config.card.no_results_selectors == ()


def test_full_custom_config():
    data = minimal_config_dict()
    data.update(
        {
            "default_currency": "cad",
            "per_page": 120,
            "wait": {"card_timeout_ms": 5000, "settle_ms": 0, "poll_ms": 100},
            "throttle": {"min_delay_s": 0.5, "max_delay_s": 1.5, "navigation_retries": 4},
            "blockers": [
                {"selector": "iframe.captcha", "message": "Captcha"},
                {"url_contains": "/login", "message": "Login"},
            ],
            "pagination": {
                "strategy": "url",
                "max_pages": 3,
                "empty_pages_to_stop": 1,
                "url": {"param": "page", "start": 0, "step": 1},
            },
            "url_rules": {
                "strip_query": True,
                "strip_fragment": False,
                "remove_params": ["ref", "utm_source"],
            },
            "session": {
                "requires_login": True,
                "login_url": "https://example.com/login",
                "state_file": "custom/sessions/{site}.json",
            },
        }
    )
    data["extract"]["card"]["exclude_selectors"] = [".badge"]
    data["extract"]["card"]["no_results_selectors"] = [".empty"]
    config = site_config_from_mapping(data)

    assert config.default_currency == "CAD"
    assert config.per_page == 120
    assert config.wait.card_timeout_ms == 5000
    assert config.wait.settle_ms == 0
    assert config.throttle.navigation_retries == 4
    assert len(config.blockers) == 2
    assert config.blockers[0].selector == "iframe.captcha"
    assert config.blockers[1].url_contains == "/login"
    assert config.pagination.strategy == "url"
    assert config.pagination.max_pages == 3
    assert config.pagination.empty_pages_to_stop == 1
    assert config.pagination.url is not None
    assert config.pagination.url.param == "page"
    assert config.pagination.url.start == 0
    assert config.pagination.url.step == 1
    assert config.url_rules.strip_query is True
    assert config.url_rules.strip_fragment is False
    assert config.url_rules.remove_params == ("ref", "utm_source")
    assert config.session.requires_login is True
    assert config.session.login_url == "https://example.com/login"
    assert config.session.state_file == "custom/sessions/example.json"
    assert config.card.exclude_selectors == (".badge",)
    assert config.card.no_results_selectors == (".empty",)


def test_click_and_scroll_pagination_config():
    data = minimal_config_dict()
    data["pagination"] = {
        "strategy": "click",
        "max_pages": 4,
        "next": {"selectors": ["a.next"], "disabled_class_fragment": "off"},
    }
    config = site_config_from_mapping(data)
    assert config.pagination.next.selectors == ("a.next",)
    assert config.pagination.next.disabled_class_fragment == "off"

    data["pagination"] = {
        "strategy": "scroll",
        "scroll": {
            "max_scrolls": 7,
            "pause_ms": 500,
            "scroll_fraction": 0.5,
            "stale_rounds": 2,
            "load_more_selectors": ["button.more"],
        },
    }
    config = site_config_from_mapping(data)
    assert config.pagination.strategy == "scroll"
    assert config.pagination.scroll.max_scrolls == 7
    assert config.pagination.scroll.pause_ms == 500
    assert config.pagination.scroll.scroll_fraction == 0.5
    assert config.pagination.scroll.stale_rounds == 2
    assert config.pagination.scroll.load_more_selectors == ("button.more",)


@pytest.mark.parametrize(
    "data,match",
    [
        (mutated(lambda d: d.pop("site")), "config.site"),
        (mutated(lambda d: d.update(site="Bad-Site")), "config.site must contain"),
        (mutated(lambda d: d.pop("display_name")), "config.display_name"),
        (mutated(lambda d: d.update(base_url="ftp://example.com")), "base_url"),
        (
            mutated(lambda d: d.update(search_url_template="https://example.com/search")),
            "search_url_template must contain",
        ),
        (mutated(lambda d: d.update(default_currency="US")), "default_currency"),
        (mutated(lambda d: d.update(per_page=0)), "per_page"),
        (mutated(lambda d: d.pop("extract")), "extract.card is required"),
        (
            mutated(lambda d: d["extract"]["card"]["fields"].pop("title")),
            "fields.title is required",
        ),
        (
            mutated(lambda d: d["extract"]["card"]["fields"].update(seller={"selectors": [".seller"]})),
            "unsupported field",
        ),
        (
            mutated(lambda d: d["extract"]["card"]["fields"].update(title={"selectors": ["li[["]})),
            "invalid CSS selector",
        ),
        (
            mutated(lambda d: d["extract"]["card"]["fields"].update(title={"selectors": [".a"], "regex": "["})),
            "invalid regex",
        ),
        (
            mutated(lambda d: d.update(pagination={"strategy": "carousel"})),
            "pagination.strategy must be one of",
        ),
        (
            mutated(lambda d: d.update(pagination={"strategy": "url"})),
            "pagination.url is required",
        ),
        (
            mutated(lambda d: d.update(pagination={"strategy": "click"})),
            "pagination.next.selectors is required",
        ),
        (
            mutated(
                lambda d: d.update(
                    pagination={"strategy": "url", "url": {"param": "p", "step": 0}}
                )
            ),
            "must not be zero",
        ),
        (
            mutated(lambda d: d.update(throttle={"min_delay_s": 5, "max_delay_s": 1})),
            "max_delay_s must be >=",
        ),
        (
            mutated(lambda d: d.update(session={"requires_login": True})),
            "login_url is required",
        ),
        (
            mutated(lambda d: d.update(session={"state_file": "x/{nope}.json"})),
            "invalid placeholder",
        ),
        (
            mutated(lambda d: d.update(session={"state_file": 5})),
            "state_file must be a non-empty string",
        ),
        (
            mutated(lambda d: d.update(blockers=[{"message": "x"}])),
            "needs at least one",
        ),
        (mutated(lambda d: d.update(unknown_key=1)), "unknown key"),
        (
            mutated(lambda d: d["extract"]["card"].update(selectors=[])),
            "at least one selector",
        ),
        (
            mutated(lambda d: d.update(pagination={"strategy": "scroll", "scroll": {"max_scrolls": 0}})),
            "max_scrolls",
        ),
        (
            mutated(lambda d: d.update(wait={"card_timeout_ms": 10})),
            "card_timeout_ms",
        ),
    ],
)
def test_invalid_configs_raise(data, match):
    with pytest.raises(ConfigError, match=match):
        site_config_from_mapping(data)


def test_config_must_be_mapping():
    with pytest.raises(ConfigError, match="YAML mapping"):
        site_config_from_mapping(["not", "a", "mapping"])  # type: ignore[arg-type]


def test_load_site_config_from_file(tmp_path: Path):
    path = tmp_path / "example.yaml"
    path.write_text(
        """
site: example
display_name: Example
base_url: https://example.com
search_url_template: "https://example.com/search?q={query}"
extract:
  card:
    selectors: ["li"]
    fields:
      title: ".title"
""",
        encoding="utf-8",
    )
    config = load_site_config(path)
    assert config.site == "example"
    assert config.card.fields["title"].selectors == (".title",)


def test_load_site_config_errors(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        load_site_config(tmp_path / "missing.yaml")

    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match="empty"):
        load_site_config(empty)

    broken = tmp_path / "broken.yaml"
    broken.write_text("site: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid YAML"):
        load_site_config(broken)


def test_builtin_configs_available():
    names = available_builtin_configs()
    assert names == ["craigslist", "ebay", "facebook_marketplace"]


def test_builtin_facebook_config():
    config = load_builtin_config("facebook_marketplace")
    assert config.site == "facebook_marketplace"
    assert config.session.requires_login is True
    assert config.session.login_url == "https://www.facebook.com/login"
    assert config.pagination.strategy == "scroll"
    assert config.pagination.scroll.max_scrolls == 15
    assert config.pagination.scroll.pause_ms == 1800
    assert config.default_currency is None
    assert config.blockers
    assert any("marketplace/item" in sel for sel in config.card.selectors)
    assert "url" in config.card.fields


def test_builtin_ebay_config():
    config = load_builtin_config("ebay")
    assert config.site == "ebay"
    assert config.pagination.strategy == "url"
    assert config.pagination.url is not None
    assert config.pagination.url.param == "_pgn"
    assert config.pagination.url.start == 1
    assert config.pagination.url.step == 1
    assert config.default_currency == "USD"
    assert config.per_page == 60
    assert config.session.requires_login is False
    assert ".s-item__title" in config.card.fields["title"].selectors


def test_builtin_craigslist_config():
    config = load_builtin_config("craigslist")
    assert config.site == "craigslist"
    assert config.pagination.strategy == "url"
    assert config.pagination.url is not None
    assert config.pagination.url.param == "s"
    assert config.pagination.url.start == 0
    assert config.pagination.url.step == 120
    assert config.session.requires_login is False
    assert config.search_url_template is not None
    assert "{region}" in config.search_url_template
    assert "div.title" in config.card.fields["title"].selectors


def test_unknown_builtin_config_and_bad_name():
    with pytest.raises(ConfigError, match="No built-in config"):
        load_builtin_config("does_not_exist")
    with pytest.raises(ConfigError, match="Invalid site config name"):
        load_builtin_config("../facebook_marketplace")
