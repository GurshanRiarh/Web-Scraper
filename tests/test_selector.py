"""Tests for the declarative CSS-selector engine."""

from __future__ import annotations

import re

import pytest

from webscraper.exceptions import ConfigError
from webscraper.selector import (
    FieldSpec,
    extract_field,
    make_soup,
    select_with_fallback,
    split_attr_shorthand,
    validate_field_selector,
)

HTML = """
<div class="card" data-id="42" id="root">
  <a class="link" href="/item/1?ref=abc">First <span>Item</span></a>
  <h3 class="title">  Road <em>Bike</em> </h3>
  <div class="meta">
    <span class="price">$1,200</span>
    <span class="price">$999</span>
    <span class="loc">Toronto, ON</span>
  </div>
  <div class="nested">outer <span>inner</span></div>
  <img class="pic" data-src="https://cdn.example.com/a.jpg" src="data:image/gif;base64,AAAA">
</div>
"""


@pytest.fixture()
def card():
    soup = make_soup(HTML)
    return soup.select_one("div.card")


def test_selector_chain_falls_back(card):
    spec = FieldSpec(selectors=(".missing", ".title"))
    assert extract_field(card, spec) == "Road Bike"


def test_selector_returns_none_when_nothing_matches(card):
    spec = FieldSpec(selectors=(".missing", ".also-missing"))
    assert extract_field(card, spec) is None


def test_attr_shorthand_and_attr_option(card):
    assert extract_field(card, FieldSpec(selectors=(".link::attr(href)",))) == (
        "/item/1?ref=abc"
    )
    assert extract_field(card, FieldSpec(selectors=(".link",), attr="href")) == (
        "/item/1?ref=abc"
    )
    assert extract_field(card, FieldSpec(selectors=(".link::text",))) == "First Item"


def test_self_selector_and_attrs(card):
    assert extract_field(card, FieldSpec(selectors=("@self::attr(data-id)",))) == "42"
    assert extract_field(card, FieldSpec(selectors=("@self",), attr="id")) == "root"
    assert extract_field(card, FieldSpec(selectors=("@self::attr(class)",))) == "card"


def test_own_text_only_direct_children(card):
    assert extract_field(card, FieldSpec(selectors=(".nested",), attr="own_text")) == "outer"
    assert extract_field(card, FieldSpec(selectors=(".nested",))) == "outer inner"


def test_regex_without_groups_uses_whole_match(card):
    spec = FieldSpec(selectors=(".price",), regex=re.compile(r"[\d,]+"), group=0)
    assert extract_field(card, spec) == "1,200"


def test_regex_with_capture_group(card):
    spec = FieldSpec(selectors=(".price",), regex=re.compile(r"\$([\d,]+)"), group=1)
    assert extract_field(card, spec) == "1,200"


def test_filter_regex_selects_matching_node(card):
    spec = FieldSpec(selectors=(".price",), filter_regex=re.compile(r"^\$1,200$"))
    assert extract_field(card, spec) == "$1,200"

    spec_miss = FieldSpec(selectors=(".price",), filter_regex=re.compile(r"^\$5$"))
    assert extract_field(card, spec_miss) is None


def test_reject_regex_and_chain_fallback(card):
    spec = FieldSpec(
        selectors=(".price", ".loc"),
        reject_regex=re.compile(r"^\$"),
    )
    assert extract_field(card, spec) == "Toronto, ON"


def test_all_joins_multiple_matches(card):
    spec = FieldSpec(selectors=(".price",), all=True, separator=" | ")
    assert extract_field(card, spec) == "$1,200 | $999"


def test_all_returns_none_when_no_matches(card):
    spec = FieldSpec(selectors=(".missing",), all=True)
    assert extract_field(card, spec) is None


def test_soup_contains_extension(card):
    spec = FieldSpec(selectors=('span:-soup-contains("$")',))
    assert extract_field(card, spec) == "$1,200"


def test_first_selector_with_value_wins(card):
    spec = FieldSpec(selectors=(".loc", ".title"))
    assert extract_field(card, spec) == "Toronto, ON"


def test_split_attr_shorthand():
    assert split_attr_shorthand("a::attr(href)") == ("a", "href")
    assert split_attr_shorthand("a::text") == ("a", "text")
    assert split_attr_shorthand("div.card") == ("div.card", None)
    assert split_attr_shorthand("@self::attr(data-id)") == ("@self", "data-id")


def test_field_spec_from_mapping_variants():
    spec = FieldSpec.from_mapping("a::attr(href)", field_name="url")
    assert spec.selectors == ("a::attr(href)",)

    spec = FieldSpec.from_mapping(
        {
            "selectors": [".price"],
            "attr": "own_text",
            "regex": r"\d+",
            "filter_regex": r"\d",
            "reject_regex": r"free",
            "group": 1,
            "all": True,
            "separator": ", ",
        },
        field_name="price",
    )
    assert spec.selectors == (".price",)
    assert spec.attr == "own_text"
    assert spec.all is True
    assert spec.separator == ", "
    assert spec.group == 1


@pytest.mark.parametrize(
    "raw,match",
    [
        (123, "selector string or a mapping"),
        ({}, "one or more non-empty selectors"),
        ({"selectors": []}, "one or more non-empty selectors"),
        ({"selectors": [""]}, "one or more non-empty selectors"),
        ({"selectors": [".a"], "bogus": 1}, "unknown option"),
        ({"selectors": [".a"], "regex": "["}, "invalid regex"),
        ({"selectors": [".a"], "regex": ""}, "regex must be"),
        ({"selectors": [".a"], "group": -1}, "group must be"),
        ({"selectors": [".a"], "attr": 5}, "attr must be"),
    ],
)
def test_field_spec_from_mapping_rejects_bad_input(raw, match):
    with pytest.raises(ConfigError, match=match):
        FieldSpec.from_mapping(raw, field_name="title")


def test_validate_field_selector():
    validate_field_selector('span:-soup-contains("$")', field_name="price")
    validate_field_selector("@self::attr(href)", field_name="url")
    with pytest.raises(ConfigError, match="invalid CSS selector"):
        validate_field_selector("li[[", field_name="title")


def test_select_with_fallback():
    soup = make_soup(HTML)
    nodes, selector = select_with_fallback(soup, (".missing", ".price", ".loc"))
    assert selector == ".price"
    assert len(nodes) == 2
    empty, none_selector = select_with_fallback(soup, (".missing",))
    assert empty == []
    assert none_selector is None
