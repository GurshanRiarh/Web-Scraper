"""CSS-selector extraction engine.

Positional arguments and attribute lookups are expressed as small, declarative
"selector chains": every field has an ordered list of CSS selectors and the
first one that produces a non-empty value wins.  This makes selectors resilient
to minor DOM changes and keeps site-specific knowledge out of Python code.

Selector dialect notes
----------------------
* Field selectors are evaluated by BeautifulSoup / SoupSieve.  Standard CSS is
  supported, plus SoupSieve extensions such as ``:-soup-contains("text")`` and
  ``:has()``.
* A selector may carry an attribute inline: ``a::attr(href)`` or ``a::text``.
  This can also be set with the ``attr`` option on a field.
* ``attr`` also accepts ``own_text`` (direct text children only), which is
  handy for wrappers whose text is split across nested inline elements.
* The reserved selector ``@self`` refers to the card element itself.  It is
  useful when the card selector points directly at an ``<a>`` element and the
  URL lives in the card's own ``href`` attribute.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence, Union

from bs4 import BeautifulSoup, Tag
from soupsieve import SelectorSyntaxError, compile as css_compile

from .exceptions import ConfigError
from .normalize import clean_text

SELF_SELECTOR = "@self"

_ATTR_SHORTHAND_RE = re.compile(
    r"^(?P<sel>.+?)::(?:(?:attr\((?P<attr>[^()]+)\))|(?P<text>text))$"
)

_ALLOWED_FIELD_KEYS = {
    "selectors",
    "attr",
    "regex",
    "filter_regex",
    "reject_regex",
    "group",
    "all",
    "separator",
}


@dataclass(frozen=True)
class FieldSpec:
    """Declarative extraction rule for a single field."""

    selectors: tuple[str, ...]
    attr: Optional[str] = None
    regex: Optional[re.Pattern[str]] = None
    filter_regex: Optional[re.Pattern[str]] = None
    reject_regex: Optional[re.Pattern[str]] = None
    group: int = 1
    all: bool = False
    separator: str = " "

    @classmethod
    def from_mapping(cls, raw: Any, *, field_name: str = "field") -> "FieldSpec":
        if isinstance(raw, str):
            raw = {"selectors": raw}
        if not isinstance(raw, dict):
            raise ConfigError(
                f"Field '{field_name}' must be a selector string or a mapping."
            )

        unknown = set(raw) - _ALLOWED_FIELD_KEYS
        if unknown:
            raise ConfigError(
                f"Field '{field_name}' has unknown option(s): "
                f"{', '.join(sorted(unknown))}."
            )

        raw_selectors = raw.get("selectors")
        if isinstance(raw_selectors, str):
            raw_selectors = [raw_selectors]
        if (
            not isinstance(raw_selectors, (list, tuple))
            or not raw_selectors
            or not all(isinstance(item, str) and item.strip() for item in raw_selectors)
        ):
            raise ConfigError(
                f"Field '{field_name}' must define one or more non-empty selectors."
            )

        attr = raw.get("attr")
        if attr is not None and (not isinstance(attr, str) or not attr.strip()):
            raise ConfigError(f"Field '{field_name}' attr must be a non-empty string.")

        group = raw.get("group", 1)
        if not isinstance(group, int) or group < 0:
            raise ConfigError(f"Field '{field_name}' group must be a non-negative integer.")

        separator = raw.get("separator", " ")
        if not isinstance(separator, str):
            raise ConfigError(f"Field '{field_name}' separator must be a string.")

        return cls(
            selectors=tuple(item.strip() for item in raw_selectors),
            attr=attr.strip() if isinstance(attr, str) else None,
            regex=_compile_pattern(raw.get("regex"), field_name, "regex"),
            filter_regex=_compile_pattern(raw.get("filter_regex"), field_name, "filter_regex"),
            reject_regex=_compile_pattern(raw.get("reject_regex"), field_name, "reject_regex"),
            group=group,
            all=bool(raw.get("all", False)),
            separator=separator,
        )


def _compile_pattern(
    pattern: Optional[str], field_name: str, option: str
) -> Optional[re.Pattern[str]]:
    if pattern is None:
        return None
    if not isinstance(pattern, str) or not pattern:
        raise ConfigError(f"Field '{field_name}' {option} must be a non-empty string.")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ConfigError(
            f"Field '{field_name}' has an invalid {option}: {exc}"
        ) from exc


def split_attr_shorthand(selector: str) -> tuple[str, Optional[str]]:
    """Split ``"a::attr(href)"`` into ``("a", "href")``."""
    selector = selector.strip()
    match = _ATTR_SHORTHAND_RE.match(selector)
    if not match:
        return selector, None
    attr = match.group("attr")
    if attr is None:
        attr = "text"
    return match.group("sel").strip(), attr.strip()


def validate_field_selector(selector: str, *, field_name: str) -> None:
    """Validate that a field selector parses as SoupSieve CSS."""
    css_selector, _ = split_attr_shorthand(selector)
    if css_selector == SELF_SELECTOR:
        return
    try:
        css_compile(css_selector)
    except (SelectorSyntaxError, NotImplementedError) as exc:
        raise ConfigError(
            f"Field '{field_name}' has an invalid CSS selector {selector!r}: {exc}"
        ) from exc


def validate_html_selector(selector: str, *, where: str) -> None:
    """Validate a page-level selector (cards, blockers, pagination) as SoupSieve CSS."""
    if not isinstance(selector, str) or not selector.strip():
        raise ConfigError(f"{where} must be a non-empty CSS selector.")
    try:
        css_compile(selector.strip())
    except (SelectorSyntaxError, NotImplementedError) as exc:
        raise ConfigError(
            f"{where} has an invalid CSS selector {selector!r}: {exc}. "
            "Page-level selectors are evaluated with BeautifulSoup/SoupSieve using standard CSS."
        ) from exc


def _node_value(node: Tag, attr: str) -> Optional[str]:
    effective = (attr or "text").strip()
    if effective == "text":
        return clean_text(node.get_text(" ", strip=True))
    if effective == "own_text":
        return clean_text(" ".join(node.find_all(string=True, recursive=False)))
    raw = node.get(effective)
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        raw = " ".join(str(part) for part in raw)
    return clean_text(raw)


def _match_nodes(element: Tag, selector: str) -> list[Tag]:
    if selector == SELF_SELECTOR:
        return [element]
    return list(element.select(selector))


def extract_field(element: Tag, spec: FieldSpec) -> Optional[str]:
    """Extract one field from a card element using its selector chain."""
    collected: list[str] = []

    for raw_selector in spec.selectors:
        css_selector, shorthand_attr = split_attr_shorthand(raw_selector)
        effective_attr = spec.attr or shorthand_attr or "text"

        try:
            nodes = _match_nodes(element, css_selector)
        except SelectorSyntaxError:
            continue

        for node in nodes:
            value = _node_value(node, effective_attr)
            if not value:
                continue
            if spec.filter_regex and not spec.filter_regex.search(value):
                continue
            if spec.reject_regex and spec.reject_regex.search(value):
                continue
            if spec.regex:
                match = spec.regex.search(value)
                if not match:
                    continue
                try:
                    value = match.group(0) if spec.regex.groups == 0 else match.group(spec.group)
                except IndexError:
                    continue
                value = clean_text(value)
                if not value:
                    continue

            if spec.all:
                collected.append(value)
            else:
                return value

        if spec.all and collected:
            joined = clean_text(spec.separator.join(collected))
            if joined:
                return joined

    return None


def select_with_fallback(
    root: Union[BeautifulSoup, Tag], selectors: Sequence[str]
) -> tuple[list[Tag], Optional[str]]:
    """Return the first selector's non-empty match set and the selector used."""
    for selector in selectors:
        try:
            nodes = list(root.select(selector))
        except (SelectorSyntaxError, NotImplementedError):
            continue
        if nodes:
            return nodes, selector
    return [], None


def select_cards(
    root: Union[BeautifulSoup, Tag], selectors: Sequence[str]
) -> list[Tag]:
    """Collect card elements matching any selector in a fallback chain.

    Selectors in a chain often describe alternative layouts for the same
    site.  Collecting from every selector keeps mixed-layout pages working;
    identical and nested duplicates are removed so each card is parsed once.
    """
    cards: list[Tag] = []
    seen_ids: set[int] = set()

    for selector in selectors:
        try:
            nodes = list(root.select(selector))
        except (SelectorSyntaxError, NotImplementedError):
            continue
        for node in nodes:
            node_id = id(node)
            if node_id in seen_ids:
                continue
            if any(id(parent) in seen_ids for parent in node.parents):
                continue
            seen_ids.add(node_id)
            cards.append(node)
    return cards


def make_soup(html: str) -> BeautifulSoup:
    """Parse HTML, preferring lxml when available."""
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")
