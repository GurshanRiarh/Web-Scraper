"""Exception hierarchy for the webscraper package."""

from __future__ import annotations


class ScraperError(Exception):
    """Base class for all scraper errors."""


class ConfigError(ScraperError):
    """Raised when a site configuration is missing or invalid."""


class DependencyError(ScraperError):
    """Raised when an optional runtime dependency is not installed."""


class ValidationError(ScraperError):
    """Raised when a scrape request is invalid."""


class NavigationError(ScraperError):
    """Raised when a page could not be loaded after retries."""


class AccessBlockedError(ScraperError):
    """Raised when a site blocks the session (login wall, CAPTCHA, ...)."""


class StructureError(ScraperError):
    """Raised when expected listing elements cannot be found on a page."""


class ExportError(ScraperError):
    """Raised when results cannot be exported."""
