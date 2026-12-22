"""Site adapter registry and factory."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Type

from ..base import BaseScraper
from ..config import (
    SiteConfig,
    available_builtin_configs,
    load_builtin_config,
    load_site_config,
)
from ..exceptions import ConfigError
from .craigslist import CraigslistScraper
from .ebay import EbayScraper
from .facebook import FacebookMarketplaceScraper

_SCRAPER_CLASSES: tuple[Type[BaseScraper], ...] = (
    FacebookMarketplaceScraper,
    EbayScraper,
    CraigslistScraper,
)

_BY_SITE: dict[str, Type[BaseScraper]] = {cls.site_name: cls for cls in _SCRAPER_CLASSES}
_ALIAS_MAP: dict[str, Type[BaseScraper]] = {}
for _cls in _SCRAPER_CLASSES:
    _ALIAS_MAP[_cls.site_name] = _cls
    for _alias in _cls.aliases:
        _ALIAS_MAP[_alias.lower()] = _cls


def _normalize_key(name: str) -> str:
    return (name or "").strip().lower().replace("-", "_").replace(" ", "_")


def available_sites() -> list[str]:
    """Return canonical site names in alphabetical order."""
    return sorted(_BY_SITE)


def available_site_keys() -> list[str]:
    """Return every accepted site name/alias in alphabetical order."""
    return sorted(_ALIAS_MAP)


def resolve_site_class(site: str) -> Type[BaseScraper]:
    """Resolve a canonical name or alias to its scraper class."""
    cls = _ALIAS_MAP.get(_normalize_key(site))
    if cls is None:
        raise ConfigError(
            f"Unknown site {site!r}. Available sites/aliases: "
            f"{', '.join(available_site_keys())}."
        )
    return cls


def canonical_site_name(site: str) -> str:
    return resolve_site_class(site).site_name


def describe_sites() -> list[dict[str, Any]]:
    """Return metadata for the ``sites`` CLI command."""
    descriptions: list[dict[str, Any]] = []
    for canonical in available_sites():
        cls = _BY_SITE[canonical]
        info: dict[str, Any] = {
            "site": canonical,
            "display_name": cls.display_name or canonical,
            "aliases": list(cls.aliases),
        }
        try:
            config = load_builtin_config(canonical)
            info["display_name"] = config.display_name
            info["requires_login"] = config.session.requires_login
            info["strategy"] = config.pagination.strategy
            info["impersonate"] = config.http.impersonate
            info["base_url"] = config.base_url
            info["config"] = str(
                Path(__file__).resolve().parent.parent
                / "site_configs"
                / f"{canonical}.yaml"
            )
            info["error"] = None
        except ConfigError as exc:
            info["requires_login"] = None
            info["strategy"] = None
            info["impersonate"] = None
            info["base_url"] = None
            info["config"] = None
            info["error"] = str(exc)
        descriptions.append(info)
    return descriptions


def create_scraper(
    site: str,
    *,
    config: Optional[SiteConfig] = None,
    config_path: Optional[str | Path] = None,
    http_settings: Optional[Any] = None,
    fetcher: Optional[Any] = None,
    logger: Optional[Any] = None,
    session_dir: Optional[str | Path] = None,
    **adapter_kwargs: Any,
) -> BaseScraper:
    """Instantiate the adapter for ``site`` with a built-in or custom config.

    Extra keyword arguments (e.g. ``sleeper``, ``rng`` or ``fetcher``) are
    forwarded to the adapter constructor, which makes the engine easy to test
    offline without making real HTTP requests.
    """
    cls = resolve_site_class(site)
    if config is not None and config_path is not None:
        raise ConfigError("Pass either config or config_path, not both.")
    if config is None:
        if config_path is not None:
            config = load_site_config(config_path)
        else:
            config = load_builtin_config(cls.site_name)
    if config.site != cls.site_name:
        raise ConfigError(
            f"Config site {config.site!r} does not match adapter {cls.site_name!r}."
        )
    return cls(
        config,
        http_settings,
        fetcher=fetcher,
        logger=logger,
        session_dir=session_dir,
        **adapter_kwargs,
    )
