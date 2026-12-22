"""Config-driven web scraper with pluggable site adapters."""

from .browser import BrowserManager, BrowserSettings
from .config import SiteConfig, load_builtin_config, load_site_config
from .models import Listing, ScrapeRequest, ScrapeResult
from .sites.registry import (
    available_sites,
    create_scraper,
    resolve_site_class,
)

__version__ = "1.0.0"

__all__ = [
    "BrowserManager",
    "BrowserSettings",
    "Listing",
    "ScrapeRequest",
    "ScrapeResult",
    "SiteConfig",
    "__version__",
    "available_sites",
    "create_scraper",
    "load_builtin_config",
    "load_site_config",
    "resolve_site_class",
]
