"""Site configuration models and YAML loader.

A site is described declaratively: HTTP impersonation, selectors, pagination
strategy, throttling, blockers, URL rules and session handling.  Python
adapters only add site-specific URL building and tiny post-processing hooks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from .exceptions import ConfigError
from .selector import FieldSpec, validate_field_selector, validate_html_selector

CONFIG_DIR = Path(__file__).resolve().parent / "site_configs"
_PAGINATION_STRATEGIES = {"none", "url", "next"}
_ALLOWED_CARD_FIELDS = {"title", "price", "location", "url", "image", "listed_at"}
_TOP_LEVEL_KEYS = {
    "site",
    "display_name",
    "base_url",
    "search_url_template",
    "default_currency",
    "per_page",
    "http",
    "blockers",
    "pagination",
    "throttle",
    "url_rules",
    "session",
    "extract",
    "notes",
}
_CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")


@dataclass(frozen=True)
class CardConfig:
    selectors: tuple[str, ...]
    fields: dict[str, FieldSpec]
    exclude_selectors: tuple[str, ...] = ()
    no_results_selectors: tuple[str, ...] = ()


@dataclass(frozen=True)
class BlockerConfig:
    message: str
    selector: Optional[str] = None
    url_contains: Optional[str] = None


@dataclass(frozen=True)
class HttpConfig:
    impersonate: str = "chrome"
    timeout_s: float = 30.0
    warmup_url: Optional[str] = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NextButtonConfig:
    selectors: tuple[str, ...] = ()
    disabled_class_fragment: str = "disabled"


@dataclass(frozen=True)
class UrlPaginationConfig:
    param: str
    start: int = 1
    step: int = 1


@dataclass(frozen=True)
class PaginationConfig:
    strategy: str = "none"
    max_pages: int = 1
    empty_pages_to_stop: int = 2
    url: Optional[UrlPaginationConfig] = None
    next: NextButtonConfig = field(default_factory=NextButtonConfig)


@dataclass(frozen=True)
class ThrottleConfig:
    min_delay_s: float = 1.0
    max_delay_s: float = 2.5
    navigation_retries: int = 2


@dataclass(frozen=True)
class UrlRules:
    strip_query: bool = False
    strip_fragment: bool = True
    remove_params: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionConfig:
    requires_login: bool = False
    login_url: Optional[str] = None
    state_file: str = "sessions/{site}.json"


@dataclass(frozen=True)
class SiteConfig:
    site: str
    display_name: str
    base_url: str
    card: CardConfig
    search_url_template: Optional[str] = None
    default_currency: Optional[str] = None
    per_page: Optional[int] = None
    http: HttpConfig = field(default_factory=HttpConfig)
    blockers: tuple[BlockerConfig, ...] = ()
    pagination: PaginationConfig = field(default_factory=PaginationConfig)
    throttle: ThrottleConfig = field(default_factory=ThrottleConfig)
    url_rules: UrlRules = field(default_factory=UrlRules)
    session: SessionConfig = field(default_factory=SessionConfig)
    notes: Optional[str] = None


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _mapping(value: Any, where: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{where} must be a mapping.")
    return value


def _check_unknown(mapping: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = set(mapping) - allowed
    if unknown:
        raise ConfigError(
            f"{where} has unknown key(s): {', '.join(sorted(str(k) for k in unknown))}."
        )


def _require_non_empty_str(mapping: Mapping[str, Any], key: str, where: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{key} must be a non-empty string.")
    return value.strip()


def _optional_str(mapping: Mapping[str, Any], key: str, where: str) -> Optional[str]:
    value = mapping.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{key} must be a non-empty string when provided.")
    return value.strip()


def _optional_bool(value: Any, where: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false.")
    return value


def _int_value(value: Any, where: str, *, minimum: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where} must be an integer.")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{where} must be >= {minimum}.")
    return value


def _float_value(
    value: Any, where: str, *, minimum: Optional[float] = None, maximum: Optional[float] = None
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where} must be a number.")
    result = float(value)
    if minimum is not None and result < minimum:
        raise ConfigError(f"{where} must be >= {minimum}.")
    if maximum is not None and result > maximum:
        raise ConfigError(f"{where} must be <= {maximum}.")
    return result


def _string_tuple(value: Any, where: str, *, required: bool = False) -> tuple[str, ...]:
    if value is None:
        if required:
            raise ConfigError(f"{where} must contain at least one selector.")
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ConfigError(f"{where} must be a selector string or list of selectors.")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{where}[{index}] must be a non-empty string.")
        result.append(item.strip())
    if required and not result:
        raise ConfigError(f"{where} must contain at least one selector.")
    return tuple(result)


# ---------------------------------------------------------------------------
# Section parsers
# ---------------------------------------------------------------------------


def _parse_http(raw: Any) -> HttpConfig:
    data = _mapping(raw, "http")
    _check_unknown(data, {"impersonate", "timeout_s", "warmup_url", "headers"}, "http")
    impersonate = data.get("impersonate", "chrome")
    if not isinstance(impersonate, str) or not impersonate.strip():
        raise ConfigError("http.impersonate must be a non-empty string.")
    timeout_s = _float_value(
        data.get("timeout_s", 30.0), "http.timeout_s", minimum=1.0, maximum=300.0
    )
    warmup_url = _optional_str(data, "warmup_url", "http")
    if warmup_url and not warmup_url.startswith(("http://", "https://")):
        raise ConfigError("http.warmup_url must start with http:// or https://.")
    raw_headers = data.get("headers")
    headers: dict[str, str] = {}
    if raw_headers is not None:
        if not isinstance(raw_headers, Mapping):
            raise ConfigError("http.headers must be a mapping of header names to values.")
        for key, value in raw_headers.items():
            if not isinstance(key, str) or not key.strip():
                raise ConfigError("http.headers keys must be non-empty strings.")
            if not isinstance(value, str):
                raise ConfigError(f"http.headers.{key} must be a string.")
            headers[key.strip()] = value
    return HttpConfig(
        impersonate=impersonate.strip(),
        timeout_s=timeout_s,
        warmup_url=warmup_url,
        headers=headers,
    )


def _parse_card(raw: Any) -> CardConfig:
    data = _mapping(raw, "extract.card")
    if not data:
        raise ConfigError("extract.card is required.")
    _check_unknown(
        data,
        {"selectors", "fields", "exclude_selectors", "no_results_selectors"},
        "extract.card",
    )

    selectors = _string_tuple(data.get("selectors"), "extract.card.selectors", required=True)
    exclude = _string_tuple(data.get("exclude_selectors"), "extract.card.exclude_selectors")
    no_results = _string_tuple(
        data.get("no_results_selectors"), "extract.card.no_results_selectors"
    )
    for selector in selectors:
        validate_html_selector(selector, where="extract.card.selectors")
    for selector in exclude:
        validate_html_selector(selector, where="extract.card.exclude_selectors")
    for selector in no_results:
        validate_html_selector(selector, where="extract.card.no_results_selectors")

    raw_fields = data.get("fields")
    if not isinstance(raw_fields, Mapping) or not raw_fields:
        raise ConfigError("extract.card.fields must be a non-empty mapping.")

    fields: dict[str, FieldSpec] = {}
    for name, raw_spec in raw_fields.items():
        if not isinstance(name, str) or name not in _ALLOWED_CARD_FIELDS:
            raise ConfigError(
                f"extract.card.fields has unsupported field {name!r}. "
                f"Supported fields: {', '.join(sorted(_ALLOWED_CARD_FIELDS))}."
            )
        spec = FieldSpec.from_mapping(raw_spec, field_name=name)
        for selector in spec.selectors:
            validate_field_selector(selector, field_name=name)
        fields[name] = spec

    if "title" not in fields:
        raise ConfigError("extract.card.fields.title is required.")

    return CardConfig(
        selectors=selectors,
        fields=fields,
        exclude_selectors=exclude,
        no_results_selectors=no_results,
    )


def _parse_blockers(raw: Any) -> tuple[BlockerConfig, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ConfigError("blockers must be a list of mappings.")
    blockers: list[BlockerConfig] = []
    for index, item in enumerate(raw):
        where = f"blockers[{index}]"
        data = _mapping(item, where)
        _check_unknown(data, {"message", "selector", "url_contains"}, where)
        message = _require_non_empty_str(data, "message", where)
        selector = _optional_str(data, "selector", where)
        url_contains = _optional_str(data, "url_contains", where)
        if not selector and not url_contains:
            raise ConfigError(f"{where} needs at least one of 'selector' or 'url_contains'.")
        if selector:
            validate_html_selector(selector, where=f"{where}.selector")
        blockers.append(
            BlockerConfig(message=message, selector=selector, url_contains=url_contains)
        )
    return tuple(blockers)


def _parse_pagination(raw: Any) -> PaginationConfig:
    data = _mapping(raw, "pagination")
    _check_unknown(
        data,
        {"strategy", "max_pages", "empty_pages_to_stop", "url", "next"},
        "pagination",
    )
    strategy = data.get("strategy", "none")
    if not isinstance(strategy, str) or strategy.lower() not in _PAGINATION_STRATEGIES:
        raise ConfigError(
            f"pagination.strategy must be one of: {', '.join(sorted(_PAGINATION_STRATEGIES))}."
        )
    strategy = strategy.lower()

    max_pages = _int_value(data.get("max_pages", 1), "pagination.max_pages", minimum=1)
    empty_pages_to_stop = _int_value(
        data.get("empty_pages_to_stop", 2), "pagination.empty_pages_to_stop", minimum=1
    )

    url_cfg: Optional[UrlPaginationConfig] = None
    if data.get("url") is not None:
        url_data = _mapping(data["url"], "pagination.url")
        _check_unknown(url_data, {"param", "start", "step"}, "pagination.url")
        param = _require_non_empty_str(url_data, "param", "pagination.url")
        start = _int_value(url_data.get("start", 1), "pagination.url.start")
        step = _int_value(url_data.get("step", 1), "pagination.url.step")
        if step == 0:
            raise ConfigError("pagination.url.step must not be zero.")
        url_cfg = UrlPaginationConfig(param=param, start=start, step=step)

    next_data = _mapping(data.get("next"), "pagination.next")
    _check_unknown(next_data, {"selectors", "disabled_class_fragment"}, "pagination.next")
    next_selectors = _string_tuple(next_data.get("selectors"), "pagination.next.selectors")
    for selector in next_selectors:
        validate_html_selector(selector, where="pagination.next.selectors")
    next_cfg = NextButtonConfig(
        selectors=next_selectors,
        disabled_class_fragment=_optional_str(
            next_data, "disabled_class_fragment", "pagination.next"
        )
        or "disabled",
    )

    if strategy == "url" and url_cfg is None:
        raise ConfigError("pagination.url is required when strategy is 'url'.")
    if strategy == "next" and not next_cfg.selectors:
        raise ConfigError("pagination.next.selectors is required when strategy is 'next'.")

    return PaginationConfig(
        strategy=strategy,
        max_pages=max_pages,
        empty_pages_to_stop=empty_pages_to_stop,
        url=url_cfg,
        next=next_cfg,
    )


def _parse_throttle(raw: Any) -> ThrottleConfig:
    data = _mapping(raw, "throttle")
    _check_unknown(data, {"min_delay_s", "max_delay_s", "navigation_retries"}, "throttle")
    min_delay = _float_value(data.get("min_delay_s", 1.0), "throttle.min_delay_s", minimum=0.0)
    max_delay = _float_value(data.get("max_delay_s", 2.5), "throttle.max_delay_s", minimum=0.0)
    if max_delay < min_delay:
        raise ConfigError("throttle.max_delay_s must be >= throttle.min_delay_s.")
    return ThrottleConfig(
        min_delay_s=min_delay,
        max_delay_s=max_delay,
        navigation_retries=_int_value(
            data.get("navigation_retries", 2), "throttle.navigation_retries", minimum=0
        ),
    )


def _parse_url_rules(raw: Any) -> UrlRules:
    data = _mapping(raw, "url_rules")
    _check_unknown(data, {"strip_query", "strip_fragment", "remove_params"}, "url_rules")
    return UrlRules(
        strip_query=_optional_bool(data.get("strip_query"), "url_rules.strip_query", False),
        strip_fragment=_optional_bool(
            data.get("strip_fragment"), "url_rules.strip_fragment", True
        ),
        remove_params=_string_tuple(data.get("remove_params"), "url_rules.remove_params"),
    )


def _parse_session(raw: Any, site_name: str) -> SessionConfig:
    data = _mapping(raw, "session")
    _check_unknown(data, {"requires_login", "login_url", "state_file"}, "session")
    requires_login = _optional_bool(
        data.get("requires_login"), "session.requires_login", False
    )
    login_url = _optional_str(data, "login_url", "session")
    if requires_login and not login_url:
        raise ConfigError("session.login_url is required when session.requires_login is true.")
    state_file = data.get("state_file", "sessions/{site}.json")
    if not isinstance(state_file, str) or not state_file.strip():
        raise ConfigError("session.state_file must be a non-empty string.")
    try:
        state_file = state_file.strip().format(site=site_name)
    except (KeyError, ValueError) as exc:
        raise ConfigError(
            f"session.state_file has an invalid placeholder: {exc}"
        ) from exc
    return SessionConfig(
        requires_login=requires_login,
        login_url=login_url,
        state_file=state_file,
    )


def site_config_from_mapping(raw: Mapping[str, Any]) -> SiteConfig:
    """Validate a decoded YAML mapping and build a ``SiteConfig``."""
    if not isinstance(raw, Mapping):
        raise ConfigError("Site config must be a YAML mapping.")
    _check_unknown(raw, _TOP_LEVEL_KEYS, "config")

    site = _require_non_empty_str(raw, "site", "config")
    if not re.fullmatch(r"[a-z0-9_]+", site):
        raise ConfigError("config.site must contain only lowercase letters, digits and underscores.")
    display_name = _require_non_empty_str(raw, "display_name", "config")
    base_url = _require_non_empty_str(raw, "base_url", "config")
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError("config.base_url must start with http:// or https://.")

    search_url_template = _optional_str(raw, "search_url_template", "config")
    if search_url_template and "{query}" not in search_url_template:
        raise ConfigError(
            "config.search_url_template must contain the {query} placeholder when provided."
        )

    default_currency = _optional_str(raw, "default_currency", "config")
    if default_currency:
        if not _CURRENCY_RE.fullmatch(default_currency):
            raise ConfigError("config.default_currency must be a 3-letter ISO currency code.")
        default_currency = default_currency.upper()

    per_page = raw.get("per_page")
    if per_page is not None:
        per_page = _int_value(per_page, "config.per_page", minimum=1)

    extract = _mapping(raw.get("extract"), "extract")
    _check_unknown(extract, {"card"}, "extract")
    if "card" not in extract:
        raise ConfigError("extract.card is required.")
    card = _parse_card(extract["card"])

    notes = _optional_str(raw, "notes", "config")

    return SiteConfig(
        site=site,
        display_name=display_name,
        base_url=base_url,
        card=card,
        search_url_template=search_url_template,
        default_currency=default_currency,
        per_page=per_page,
        http=_parse_http(raw.get("http")),
        blockers=_parse_blockers(raw.get("blockers")),
        pagination=_parse_pagination(raw.get("pagination")),
        throttle=_parse_throttle(raw.get("throttle")),
        url_rules=_parse_url_rules(raw.get("url_rules")),
        session=_parse_session(raw.get("session"), site),
        notes=notes,
    )


def load_site_config(path: str | Path) -> SiteConfig:
    """Load and validate a site configuration from a YAML file."""
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"Config file not found: {config_path}")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Could not read config {config_path}: {exc}") from exc
    if raw is None:
        raise ConfigError(f"Config file {config_path} is empty.")
    return site_config_from_mapping(raw)


def available_builtin_configs() -> list[str]:
    """Return built-in site config names (file stems) sorted alphabetically."""
    return sorted(path.stem for path in CONFIG_DIR.glob("*.yaml"))


def load_builtin_config(site_name: str) -> SiteConfig:
    """Load a built-in configuration by canonical site name."""
    if not re.fullmatch(r"[a-z0-9_]+", site_name):
        raise ConfigError(f"Invalid site config name: {site_name!r}")
    path = CONFIG_DIR / f"{site_name}.yaml"
    if not path.is_file():
        available = ", ".join(available_builtin_configs()) or "(none)"
        raise ConfigError(
            f"No built-in config for site {site_name!r}. Available: {available}."
        )
    return load_site_config(path)
