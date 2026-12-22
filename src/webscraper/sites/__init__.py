"""Site adapters and registry."""

from .craigslist import CraigslistScraper
from .ebay import EbayScraper
from .facebook import FacebookMarketplaceScraper
from .registry import (
    available_site_keys,
    available_sites,
    canonical_site_name,
    create_scraper,
    describe_sites,
    resolve_site_class,
)

__all__ = [
    "CraigslistScraper",
    "EbayScraper",
    "FacebookMarketplaceScraper",
    "available_site_keys",
    "available_sites",
    "canonical_site_name",
    "create_scraper",
    "describe_sites",
    "resolve_site_class",
]
