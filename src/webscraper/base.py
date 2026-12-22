"""Site-agnostic scraping engine over plain HTTP.

Subclasses only describe *how to build a search URL* and optionally tweak
post-processing.  Everything else - HTTP lifecycle, cookie persistence,
blocker/no-results detection, pagination strategies, de-duplication,
throttling, callbacks and result assembly - lives here and is driven by the
YAML site configuration.
"""

from __future__ import annotations

import logging
import random
import time
from abc import ABC
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, ClassVar, Optional
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag
from soupsieve import SelectorSyntaxError

from .config import SiteConfig
from .exceptions import (
    AccessBlockedError,
    ConfigError,
    NavigationError,
    StructureError,
    ValidationError,
)
from .http_client import HttpSettings, build_http_client
from .models import (
    Listing,
    ListingCollector,
    ScrapeRequest,
    ScrapeResult,
    utc_now_iso,
)
from .normalize import extract_id_from_url, normalize_url, region_slug
from .parser import parse_card_element
from .selector import make_soup, select_cards

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
BLOCKED_STATUS_CODES = frozenset({401, 403, 429})


@dataclass
class _FetchedPage:
    url: str
    status_code: int
    html: str
    soup: BeautifulSoup


@dataclass
class _PageResult:
    pages_visited: int
    final_url: str


@dataclass
class _CollectResult:
    added: int
    no_results: bool = False


class BaseScraper(ABC):
    """Generic config-driven HTTP scraper. Subclass per site."""

    site_name: ClassVar[str] = ""
    aliases: ClassVar[tuple[str, ...]] = ()
    display_name: ClassVar[str] = ""
    url_id_patterns: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        config: SiteConfig,
        http_settings: Optional[HttpSettings] = None,
        *,
        fetcher: Optional[Any] = None,
        logger: Optional[logging.Logger] = None,
        sleeper: Callable[[float], None] = time.sleep,
        rng: Optional[random.Random] = None,
        session_dir: Optional[str | Path] = None,
    ) -> None:
        self.config = config
        self.settings = http_settings or HttpSettings()
        self.fetcher = fetcher
        self.logger = logger or logging.getLogger(f"webscraper.{config.site}")
        self.sleeper = sleeper
        self.rng = rng or random.Random()
        self.session_dir = Path(session_dir) if session_dir is not None else None

    # -- hooks for subclasses ---------------------------------------------

    def build_search_url(self, query: str, location: Optional[str] = None) -> str:
        """Build a search URL from the configured template."""
        if not query or not query.strip():
            raise ValidationError("--query is required when --url is not provided.")
        template = self.config.search_url_template
        if not template:
            raise ConfigError(
                f"Site {self.site_name!r} has no search_url_template; pass --url instead."
            )
        context = {
            "query": quote_plus(query.strip()),
            "location": quote_plus((location or "").strip()),
            "region": region_slug(location),
            "per_page": self.config.per_page or "",
        }
        try:
            return template.format(**context)
        except KeyError as exc:
            raise ValidationError(
                f"Site {self.site_name!r} search URL template needs the placeholder {exc}. "
                "Pass --location (and --query) or use --url."
            ) from exc

    def postprocess_listing(self, listing: Listing) -> Optional[Listing]:
        """Site-specific normalization/filtering hook applied to every listing."""
        if self.url_id_patterns and not listing.listing_id:
            listing.listing_id = extract_id_from_url(listing.url, self.url_id_patterns)
        return listing

    def next_page_url(self, current_url: str, next_page_number: int) -> Optional[str]:
        """Compute the next page URL for the ``url`` pagination strategy."""
        url_cfg = self.config.pagination.url
        if url_cfg is None:
            return None
        parts = urlsplit(current_url)
        pairs = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key != url_cfg.param
        ]
        value = url_cfg.start + (next_page_number - 1) * url_cfg.step
        pairs.append((url_cfg.param, str(value)))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))

    # -- small helpers -----------------------------------------------------

    def _require_location(self, location: Optional[str], hint: str) -> str:
        cleaned = (location or "").strip()
        if not cleaned:
            raise ValidationError(
                f"{self.display_name or self.site_name} requires --location ({hint}) "
                "or a direct --url."
            )
        return cleaned

    def effective_max_pages(self, request: ScrapeRequest) -> int:
        """Return the page limit that will actually be used."""
        if request.max_pages:
            return request.max_pages
        return self.config.pagination.max_pages

    def state_file_path(self) -> Path:
        configured = Path(self.config.session.state_file)
        if self.session_dir is not None:
            return self.session_dir / configured.name
        return configured

    def _session_state_path(self) -> Optional[Path]:
        path = self.state_file_path()
        if self.config.session.requires_login or path.is_file():
            return path
        return None

    def _human_delay(self) -> None:
        throttle = self.config.throttle
        if throttle.max_delay_s <= 0:
            return
        delay = self.rng.uniform(throttle.min_delay_s, throttle.max_delay_s)
        if delay > 0:
            self.logger.debug("Waiting %.2fs before next page.", delay)
            self.sleeper(delay)

    def resolve_start_url(self, request: ScrapeRequest) -> str:
        if request.url:
            url = request.url.strip()
            if not url.startswith(("http://", "https://")):
                raise ValidationError("--url must start with http:// or https://.")
            return url
        return self.build_search_url(request.query or "", request.location)

    # -- HTTP interactions -------------------------------------------------

    def _build_fetcher(self, state_file: Optional[Path]) -> Any:
        return build_http_client(
            impersonate=self.config.http.impersonate,
            timeout_s=self.config.http.timeout_s,
            headers=self.config.http.headers,
            settings=self.settings,
            logger=self.logger,
            session_file=state_file,
        )

    def _check_blockers(self, page: _FetchedPage) -> None:
        for blocker in self.config.blockers:
            if blocker.url_contains and blocker.url_contains.lower() in page.url.lower():
                raise AccessBlockedError(
                    f"[{self.site_name}] {blocker.message} (url: {page.url})"
                )
            if blocker.selector:
                try:
                    if page.soup.select(blocker.selector):
                        raise AccessBlockedError(
                            f"[{self.site_name}] {blocker.message} (url: {page.url})"
                        )
                except AccessBlockedError:
                    raise
                except (SelectorSyntaxError, NotImplementedError):
                    self.logger.debug(
                        "Blocker selector %r could not be evaluated.", blocker.selector
                    )

    def _has_no_results_marker(self, page: _FetchedPage) -> bool:
        for selector in self.config.card.no_results_selectors:
            try:
                if page.soup.select(selector):
                    return True
            except (SelectorSyntaxError, NotImplementedError):
                continue
        return False

    @staticmethod
    def _retry_delay(response: Any, attempt: int) -> float:
        try:
            headers = getattr(response, "headers", {}) or {}
            retry_after = headers.get("retry-after") or headers.get("Retry-After")
            if retry_after is not None:
                return max(0.0, min(float(retry_after), 60.0))
        except (TypeError, ValueError):
            pass
        return min(2.0 * (2**attempt), 10.0)

    def _fetch_page(self, url: str, *, referer: Optional[str] = None) -> _FetchedPage:
        retries = max(0, int(self.config.throttle.navigation_retries))
        attempts = retries + 1
        last_error: Optional[BaseException] = None

        for attempt in range(attempts):
            if attempt == 0:
                self.logger.info("Loading %s", url)
            else:
                self.logger.info("Retrying %s (attempt %d/%d)", url, attempt + 1, attempts)
            try:
                response = self.fetcher.fetch(
                    url,
                    referer=referer,
                    warmup_url=self.config.http.warmup_url,
                )
            except Exception as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    delay = min(2.0 * (2**attempt), 10.0)
                    self.logger.warning(
                        "HTTP attempt %d/%d failed for %s: %s; retrying in %.1fs.",
                        attempt + 1,
                        attempts,
                        url,
                        exc,
                        delay,
                    )
                    self.sleeper(delay)
                    continue
                if isinstance(exc, NavigationError):
                    raise
                raise NavigationError(
                    f"[{self.site_name}] Failed to load {url} after {attempts} attempt(s): {exc}"
                ) from exc

            status = int(getattr(response, "status_code", 0) or 0)
            if status in RETRYABLE_STATUS_CODES and attempt + 1 < attempts:
                delay = self._retry_delay(response, attempt)
                self.logger.warning(
                    "HTTP %d for %s; retrying in %.1fs (attempt %d/%d).",
                    status,
                    url,
                    delay,
                    attempt + 1,
                    attempts,
                )
                self.sleeper(delay)
                continue

            html = getattr(response, "text", "") or ""
            final_url = str(getattr(response, "url", "") or url)
            page = _FetchedPage(
                url=final_url,
                status_code=status,
                html=html,
                soup=make_soup(html),
            )
            self._check_blockers(page)

            if status in BLOCKED_STATUS_CODES:
                raise AccessBlockedError(
                    f"[{self.site_name}] HTTP {status} while loading {final_url}. "
                    "The site may be rate-limiting or blocking this connection; slow down, "
                    "refresh cookies, change --impersonate, or use --proxy."
                )
            if status >= 400:
                raise NavigationError(
                    f"[{self.site_name}] HTTP {status} while loading {final_url}."
                )
            return page

        raise NavigationError(
            f"[{self.site_name}] Failed to load {url} after {attempts} attempt(s): {last_error}"
        )

    # -- extraction --------------------------------------------------------

    def _collect_current_page(
        self,
        page: _FetchedPage,
        collector: ListingCollector,
        on_listing: Optional[Callable[[Listing], None]],
        warnings: list[str],
    ) -> _CollectResult:
        if self._has_no_results_marker(page):
            self.logger.info("No listings found on this page (no-results marker detected).")
            return _CollectResult(added=0, no_results=True)

        cards = select_cards(page.soup, self.config.card.selectors)
        if not cards:
            tried = ", ".join(repr(selector) for selector in self.config.card.selectors)
            raise StructureError(
                f"[{self.site_name}] No listing cards found on {page.url!r} "
                f"(HTTP {page.status_code}). Tried: {tried}. "
                "The page layout may have changed or a blocker may be present - "
                "update the site YAML config or import fresh cookies."
            )

        added = 0
        valid = 0
        for card in cards:
            if collector.is_full:
                break
            listing = parse_card_element(card, self.config, page.url)
            if listing is None:
                continue
            processed = self.postprocess_listing(listing)
            if processed is None:
                continue
            valid += 1
            if collector.add(processed):
                added += 1
            if on_listing is not None:
                on_listing(processed)

        if valid == 0:
            message = (
                f"Matched {len(cards)} card(s) for {self.site_name} but extracted no "
                "usable listings; check the field selectors in the site config."
            )
            warnings.append(message)
            self.logger.warning(message)
        return _CollectResult(added=added, no_results=False)

    # -- pagination strategies --------------------------------------------

    def _scrape_single(
        self,
        start_url: str,
        collector: ListingCollector,
        on_listing: Optional[Callable[[Listing], None]],
        warnings: list[str],
    ) -> _PageResult:
        page = self._fetch_page(start_url)
        outcome = self._collect_current_page(page, collector, on_listing, warnings)
        self.logger.info(
            "Page 1: +%d new listing(s) (total %d/%d).",
            outcome.added,
            len(collector),
            collector.max_items,
        )
        return _PageResult(pages_visited=1, final_url=page.url)

    def _scrape_url_pagination(
        self,
        request: ScrapeRequest,
        start_url: str,
        collector: ListingCollector,
        on_listing: Optional[Callable[[Listing], None]],
        warnings: list[str],
    ) -> _PageResult:
        pagination = self.config.pagination
        max_pages = self.effective_max_pages(request)
        current_url: Optional[str] = start_url
        referer: Optional[str] = None
        final_url = start_url
        pages_visited = 0
        empty_pages = 0
        visited: set[str] = set()
        page_number = 1

        while current_url and page_number <= max_pages and not collector.is_full:
            visited.add(current_url)
            page = self._fetch_page(current_url, referer=referer)
            outcome = self._collect_current_page(page, collector, on_listing, warnings)
            pages_visited += 1
            final_url = page.url
            referer = page.url
            self.logger.info(
                "Page %d: +%d new listing(s) (total %d/%d).",
                page_number,
                outcome.added,
                len(collector),
                collector.max_items,
            )

            if outcome.no_results or collector.is_full or page_number >= max_pages:
                break

            if outcome.added == 0:
                empty_pages += 1
                if empty_pages >= pagination.empty_pages_to_stop:
                    self.logger.info(
                        "Stopping after %d consecutive page(s) with no new listings.",
                        empty_pages,
                    )
                    break
            else:
                empty_pages = 0

            next_number = page_number + 1
            next_url = self.next_page_url(final_url, next_number)
            if not next_url or next_url == final_url:
                self.logger.info("No next page URL available; stopping.")
                break
            if next_url in visited:
                self.logger.info("Next page URL was already visited; stopping.")
                break

            self._human_delay()
            current_url = next_url
            page_number = next_number

        return _PageResult(pages_visited=pages_visited, final_url=final_url)

    def _is_disabled_next(self, node: Tag) -> bool:
        fragment = self.config.pagination.next.disabled_class_fragment.lower()
        aria_disabled = node.get("aria-disabled")
        if isinstance(aria_disabled, str) and aria_disabled.lower() == "true":
            return True
        if node.has_attr("disabled"):
            return True
        classes = " ".join(node.get("class") or []).lower()
        if fragment and fragment in classes:
            return True
        parent = node.parent
        if isinstance(parent, Tag):
            parent_classes = " ".join(parent.get("class") or []).lower()
            if fragment and fragment in parent_classes:
                return True
        return False

    def _find_next_url(self, page: _FetchedPage) -> Optional[str]:
        for selector in self.config.pagination.next.selectors:
            try:
                nodes = page.soup.select(selector)
            except (SelectorSyntaxError, NotImplementedError):
                continue
            for node in nodes:
                if not isinstance(node, Tag) or self._is_disabled_next(node):
                    continue
                href = node.get("href")
                if not href and node.name != "a":
                    link = node.find("a", href=True)
                    if isinstance(link, Tag):
                        href = link.get("href")
                if not isinstance(href, str) or not href.strip():
                    continue
                lowered = href.strip().lower()
                if lowered.startswith(("#", "javascript:")):
                    continue
                resolved = normalize_url(href, page.url, strip_fragment=True)
                if resolved:
                    return resolved
        return None

    def _scrape_next_pagination(
        self,
        request: ScrapeRequest,
        start_url: str,
        collector: ListingCollector,
        on_listing: Optional[Callable[[Listing], None]],
        warnings: list[str],
    ) -> _PageResult:
        pagination = self.config.pagination
        max_pages = self.effective_max_pages(request)
        current_url: Optional[str] = start_url
        referer: Optional[str] = None
        final_url = start_url
        pages_visited = 0
        empty_pages = 0
        visited: set[str] = set()
        page_number = 1

        while current_url and page_number <= max_pages and not collector.is_full:
            visited.add(current_url)
            page = self._fetch_page(current_url, referer=referer)
            outcome = self._collect_current_page(page, collector, on_listing, warnings)
            pages_visited += 1
            final_url = page.url
            referer = page.url
            self.logger.info(
                "Page %d: +%d new listing(s) (total %d/%d).",
                page_number,
                outcome.added,
                len(collector),
                collector.max_items,
            )

            if outcome.no_results or collector.is_full or page_number >= max_pages:
                break

            if outcome.added == 0:
                empty_pages += 1
                if empty_pages >= pagination.empty_pages_to_stop:
                    self.logger.info(
                        "Stopping after %d consecutive page(s) with no new listings.",
                        empty_pages,
                    )
                    break
            else:
                empty_pages = 0

            next_url = self._find_next_url(page)
            if not next_url:
                self.logger.info("Next-page link not found; stopping.")
                break
            if next_url == page.url or next_url in visited:
                self.logger.info("Next-page link points to an already visited URL; stopping.")
                break

            self._human_delay()
            current_url = next_url
            page_number += 1

        return _PageResult(pages_visited=pages_visited, final_url=final_url)

    # -- public API --------------------------------------------------------

    def scrape(
        self,
        request: ScrapeRequest,
        *,
        on_listing: Optional[Callable[[Listing], None]] = None,
    ) -> ScrapeResult:
        start_url = self.resolve_start_url(request)
        started_at = utc_now_iso()
        started = time.monotonic()
        warnings: list[str] = []
        state_path = self._session_state_path()
        if self.config.session.requires_login and (
            state_path is None or not self.state_file_path().is_file()
        ):
            warnings.append(
                f"No saved session found at {self.state_file_path()}. "
                f"Import browser cookies with `webscraper cookies import {self.site_name} <file>` "
                "if the site requires login."
            )

        collector = ListingCollector(request.max_items)
        own_fetcher = self.fetcher is None
        previous_fetcher = self.fetcher
        fetcher = self.fetcher if not own_fetcher else self._build_fetcher(state_path)
        if not hasattr(fetcher, "fetch"):
            raise ConfigError("Fetcher must provide a fetch(url, referer=..., warmup_url=...) method.")
        self.fetcher = fetcher

        try:
            strategy = self.config.pagination.strategy
            if strategy == "none":
                outcome = self._scrape_single(start_url, collector, on_listing, warnings)
            elif strategy == "url":
                outcome = self._scrape_url_pagination(
                    request, start_url, collector, on_listing, warnings
                )
            elif strategy == "next":
                outcome = self._scrape_next_pagination(
                    request, start_url, collector, on_listing, warnings
                )
            else:  # pragma: no cover - guarded by config validation
                raise ConfigError(f"Unsupported pagination strategy {strategy!r}.")
        finally:
            if own_fetcher:
                if self.settings.save_session and hasattr(fetcher, "save_cookies"):
                    try:
                        fetcher.save_cookies(self.state_file_path())
                    except Exception as exc:
                        self.logger.warning(
                            "Could not save session cookies to %s: %s",
                            self.state_file_path(),
                            exc,
                        )
                if hasattr(fetcher, "close"):
                    fetcher.close()
            self.fetcher = previous_fetcher

        finished_at = utc_now_iso()
        return ScrapeResult(
            site=self.site_name,
            request=request,
            listings=list(collector.items),
            start_url=start_url,
            final_url=outcome.final_url,
            pages_visited=outcome.pages_visited,
            warnings=warnings,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=round(time.monotonic() - started, 3),
        )
