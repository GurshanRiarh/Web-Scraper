"""Site-agnostic scraping engine.

Subclasses only describe *how to build a search URL* and optionally tweak
post-processing.  Everything else - browser lifecycle, waiting, blocker
detection, pagination strategies, de-duplication, throttling, result assembly -
lives here and is driven by the YAML site configuration.
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
from abc import ABC
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, ClassVar, Optional, Sequence
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from .browser import (
    BrowserManager,
    BrowserSettings,
    PlaywrightError,
    goto_with_retry,
)
from .config import SiteConfig
from .exceptions import (
    AccessBlockedError,
    ConfigError,
    NavigationError,
    StructureError,
    ValidationError,
)
from .models import (
    Listing,
    ListingCollector,
    ScrapeRequest,
    ScrapeResult,
    utc_now_iso,
)
from .normalize import extract_id_from_url, normalize_url, region_slug
from .parser import parse_cards_outer_html

SCROLL_POLL_FLOOR_MS = 50
MAX_CLICK_CANDIDATES = 10


@dataclass
class _Outcome:
    pages_visited: int
    final_url: str


class BaseScraper(ABC):
    """Generic config-driven scraper. Subclass per site."""

    site_name: ClassVar[str] = ""
    aliases: ClassVar[tuple[str, ...]] = ()
    display_name: ClassVar[str] = ""
    url_id_patterns: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        config: SiteConfig,
        browser_settings: Optional[BrowserSettings] = None,
        *,
        browser: Optional[BrowserManager] = None,
        logger: Optional[logging.Logger] = None,
        sleeper: Callable[[float], None] = time.sleep,
        rng: Optional[random.Random] = None,
        session_dir: Optional[str | Path] = None,
    ) -> None:
        self.config = config
        self.settings = browser_settings or BrowserSettings()
        self.browser = browser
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
        """Return the page (or scroll-round) limit that will actually be used."""
        if request.max_pages:
            return request.max_pages
        pagination = self.config.pagination
        if pagination.strategy == "scroll":
            return pagination.scroll.max_scrolls
        return pagination.max_pages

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

    # -- browser interactions ---------------------------------------------

    def _check_blockers(self, page: Any) -> None:
        page_url = getattr(page, "url", "") or ""
        for blocker in self.config.blockers:
            if blocker.url_contains and blocker.url_contains.lower() in page_url.lower():
                raise AccessBlockedError(
                    f"[{self.site_name}] {blocker.message} (url: {page_url})"
                )
            if blocker.selector:
                try:
                    locator = page.locator(blocker.selector)
                    if locator.count() > 0 and locator.first.is_visible():
                        raise AccessBlockedError(
                            f"[{self.site_name}] {blocker.message} (url: {page_url})"
                        )
                except AccessBlockedError:
                    raise
                except Exception:
                    self.logger.debug(
                        "Could not evaluate blocker selector %r.", blocker.selector, exc_info=True
                    )

    def _wait_for_cards(self, page: Any) -> Optional[str]:
        """Wait until a card selector matches. Returns selector or None for no-results."""
        timeout_ms = max(self.config.wait.card_timeout_ms, 100)
        poll_ms = max(self.config.wait.poll_ms, 10)
        deadline = time.monotonic() + timeout_ms / 1000.0
        selectors = self.config.card.selectors

        while True:
            self._check_blockers(page)

            for selector in selectors:
                try:
                    if page.locator(selector).count() > 0:
                        return selector
                except Exception as exc:
                    self.logger.debug("Card selector %r failed while polling: %s", selector, exc)

            if self._has_no_results_marker(page):
                return None

            if time.monotonic() >= deadline:
                tried = ", ".join(repr(selector) for selector in selectors)
                page_url = getattr(page, "url", "")
                raise StructureError(
                    f"[{self.site_name}] No listing cards appeared on {page_url!r} within "
                    f"{timeout_ms} ms. Tried: {tried}. The page layout may have changed - "
                    "update the site YAML config."
                )
            page.wait_for_timeout(poll_ms)

    def _has_no_results_marker(self, page: Any) -> bool:
        for selector in self.config.card.no_results_selectors:
            try:
                locator = page.locator(selector)
                if locator.count() > 0 and locator.first.is_visible():
                    return True
            except Exception:
                continue
        return False

    def _selector_outer_htmls(self, page: Any, selector: str) -> list[str]:
        try:
            locator = page.locator(selector)
            result = locator.evaluate_all("els => els.map(el => el.outerHTML)")
            return [item for item in result if isinstance(item, str) and item]
        except Exception as exc:
            self.logger.debug(
                "Bulk card extraction failed for %r (%s); falling back to per-card reads.",
                selector,
                exc,
            )

        locator = page.locator(selector)
        count = locator.count()
        htmls: list[str] = []
        for index in range(count):
            try:
                htmls.append(locator.nth(index).evaluate("el => el.outerHTML"))
            except Exception as card_exc:
                self.logger.debug("Skipping detached card %d: %s", index, card_exc)
        return htmls

    def _card_outer_htmls(self, page: Any) -> list[str]:
        """Read cards from every selector in the chain, de-duplicating HTML."""
        htmls: list[str] = []
        seen: set[str] = set()
        errors: list[str] = []
        for selector in self.config.card.selectors:
            try:
                found = self._selector_outer_htmls(page, selector)
            except Exception as exc:
                errors.append(f"{selector!r}: {exc}")
                continue
            for html in found:
                if html in seen:
                    continue
                seen.add(html)
                htmls.append(html)
        if not htmls and errors:
            raise StructureError(
                f"[{self.site_name}] Could not read listing cards: {'; '.join(errors)}"
            )
        return htmls

    def _collect_current_page(self, page: Any, collector: ListingCollector) -> int:
        selector = self._wait_for_cards(page)
        if selector is None:
            self.logger.info("No listings found on this page (no-results marker detected).")
            return 0

        htmls = self._card_outer_htmls(page)
        if not htmls:
            self.logger.warning("Card selector %r matched but returned no HTML.", selector)
            return 0

        parsed = parse_cards_outer_html(htmls, self.config, page.url)
        added = 0
        valid = 0
        for listing in parsed:
            if collector.is_full:
                break
            processed = self.postprocess_listing(listing)
            if processed is None:
                continue
            valid += 1
            if collector.add(processed):
                added += 1

        if valid == 0:
            self.logger.warning(
                "Matched %d card(s) for %s but extracted no usable listings; "
                "check the field selectors in the site config.",
                len(htmls),
                self.site_name,
            )
        return added

    # -- pagination strategies --------------------------------------------

    def _scrape_single(self, page: Any, start_url: str, collector: ListingCollector) -> _Outcome:
        goto_with_retry(
            page,
            start_url,
            retries=self.config.throttle.navigation_retries,
            logger=self.logger,
            sleeper=self.sleeper,
        )
        self._settle(page)
        self._check_blockers(page)
        added = self._collect_current_page(page, collector)
        self.logger.info(
            "Page 1: +%d new listing(s) (total %d/%d).",
            added,
            len(collector),
            collector.max_items,
        )
        return _Outcome(pages_visited=1, final_url=getattr(page, "url", start_url) or start_url)

    def _scrape_url_pagination(
        self, page: Any, request: ScrapeRequest, start_url: str, collector: ListingCollector
    ) -> _Outcome:
        pagination = self.config.pagination
        max_pages = request.max_pages or pagination.max_pages
        current_url: Optional[str] = start_url
        final_url = start_url
        pages_visited = 0
        empty_pages = 0
        visited: set[str] = set()
        page_number = 1

        while current_url and page_number <= max_pages and not collector.is_full:
            visited.add(current_url)
            goto_with_retry(
                page,
                current_url,
                retries=self.config.throttle.navigation_retries,
                logger=self.logger,
                sleeper=self.sleeper,
            )
            self._settle(page)
            self._check_blockers(page)
            added = self._collect_current_page(page, collector)
            pages_visited += 1
            final_url = getattr(page, "url", start_url) or current_url
            self.logger.info(
                "Page %d: +%d new listing(s) (total %d/%d).",
                page_number,
                added,
                len(collector),
                collector.max_items,
            )

            if collector.is_full or page_number >= max_pages:
                break

            if added == 0:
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

        return _Outcome(pages_visited=pages_visited, final_url=final_url)

    def _scrape_click_pagination(
        self, page: Any, request: ScrapeRequest, start_url: str, collector: ListingCollector
    ) -> _Outcome:
        pagination = self.config.pagination
        max_pages = request.max_pages or pagination.max_pages

        goto_with_retry(
            page,
            start_url,
            retries=self.config.throttle.navigation_retries,
            logger=self.logger,
            sleeper=self.sleeper,
        )
        self._settle(page)

        pages_visited = 0
        empty_pages = 0
        final_url = start_url

        while not collector.is_full and pages_visited < max_pages:
            self._check_blockers(page)
            added = self._collect_current_page(page, collector)
            pages_visited += 1
            final_url = getattr(page, "url", start_url) or start_url
            self.logger.info(
                "Page %d: +%d new listing(s) (total %d/%d).",
                pages_visited,
                added,
                len(collector),
                collector.max_items,
            )

            if collector.is_full or pages_visited >= max_pages:
                break

            if added == 0:
                empty_pages += 1
                if empty_pages >= pagination.empty_pages_to_stop:
                    self.logger.info(
                        "Stopping after %d consecutive page(s) with no new listings.",
                        empty_pages,
                    )
                    break
            else:
                empty_pages = 0

            next_locator = self._find_visible_locator(page, pagination.next.selectors)
            if next_locator is None:
                self.logger.info("Next-page control not found; stopping.")
                break
            if self._is_disabled(next_locator):
                self.logger.info("Next-page control is disabled; stopping.")
                break

            before_url = getattr(page, "url", "")
            before_signature = self._content_signature(page)
            if not self._click_next(page, next_locator):
                self.logger.info("Could not advance to the next page; stopping.")
                break

            self._wait_for_content_change(page, before_url, before_signature)
            self._human_delay()

        return _Outcome(pages_visited=pages_visited, final_url=final_url)

    def _scrape_scroll(
        self, page: Any, request: ScrapeRequest, start_url: str, collector: ListingCollector
    ) -> _Outcome:
        scroll_cfg = self.config.pagination.scroll
        max_rounds = request.max_pages or scroll_cfg.max_scrolls

        goto_with_retry(
            page,
            start_url,
            retries=self.config.throttle.navigation_retries,
            logger=self.logger,
            sleeper=self.sleeper,
        )
        self._settle(page)
        self._check_blockers(page)

        rounds = 0
        stale_rounds = 0
        final_url = start_url

        while rounds < max_rounds and not collector.is_full:
            added = self._collect_current_page(page, collector)
            rounds += 1
            final_url = getattr(page, "url", start_url) or start_url
            self.logger.info(
                "Scroll pass %d: +%d new listing(s) (total %d/%d).",
                rounds,
                added,
                len(collector),
                collector.max_items,
            )

            if collector.is_full or rounds >= max_rounds:
                break

            if self._wait_for_cards_quietly(page) is None:
                self.logger.info("No listings present; stopping scroll.")
                break

            self._maybe_click_load_more(page)

            if added == 0:
                stale_rounds += 1
                if stale_rounds >= scroll_cfg.stale_rounds:
                    self.logger.info(
                        "No new listings after %d scroll pass(es); stopping.", stale_rounds
                    )
                    break
            else:
                stale_rounds = 0

            self._scroll_down(page, scroll_cfg.scroll_fraction)
            page.wait_for_timeout(scroll_cfg.pause_ms)

        return _Outcome(pages_visited=rounds, final_url=final_url)

    def _wait_for_cards_quietly(self, page: Any) -> Optional[str]:
        """Return a matching card selector without waiting (None when absent)."""
        for selector in self.config.card.selectors:
            try:
                if page.locator(selector).count() > 0:
                    return selector
            except Exception:
                continue
        return None

    def _scroll_down(self, page: Any, fraction: float) -> None:
        jittered = max(0.1, fraction * self.rng.uniform(0.9, 1.1))
        try:
            page.evaluate(
                "(fraction) => window.scrollBy(0, Math.max(window.innerHeight * fraction, 300))",
                jittered,
            )
        except Exception as exc:
            self.logger.debug("Scroll step failed: %s", exc)

    def _maybe_click_load_more(self, page: Any) -> bool:
        selectors = self.config.pagination.scroll.load_more_selectors
        if not selectors:
            return False
        locator = self._find_visible_locator(page, selectors)
        if locator is None:
            return False
        try:
            locator.click(timeout=min(self.settings.timeout_ms, 5000))
            self.logger.debug("Clicked a load-more control.")
            page.wait_for_timeout(self.config.wait.poll_ms)
            return True
        except Exception as exc:
            self.logger.debug("Load-more click failed: %s", exc)
            return False

    def _find_visible_locator(self, page: Any, selectors: Sequence[str]) -> Any:
        for selector in selectors:
            try:
                locator = page.locator(selector)
                count = locator.count()
            except Exception:
                continue
            for index in range(min(count, MAX_CLICK_CANDIDATES)):
                candidate = locator.nth(index)
                try:
                    if candidate.is_visible():
                        return candidate
                except Exception:
                    continue
        return None

    def _is_disabled(self, locator: Any) -> bool:
        fragment = self.config.pagination.next.disabled_class_fragment.lower()
        try:
            aria_disabled = locator.get_attribute("aria-disabled")
            if aria_disabled and aria_disabled.lower() == "true":
                return True
            if locator.get_attribute("disabled") is not None:
                return True
            classes = locator.get_attribute("class") or ""
            if fragment and fragment in classes.lower():
                return True
        except Exception:
            pass
        try:
            if locator.evaluate(
                "el => Boolean(el.closest('[aria-disabled=\"true\"], [disabled]'))"
            ):
                return True
            if fragment and locator.evaluate(
                "(el, fragment) => {"
                " const parent = el.closest('li, .pagination, nav');"
                " return parent ? String(parent.className || '').toLowerCase().includes(fragment) : false;"
                "}",
                fragment,
            ):
                return True
        except Exception:
            pass
        return False

    def _click_next(self, page: Any, locator: Any) -> bool:
        before_url = getattr(page, "url", "")
        try:
            href = locator.get_attribute("href")
        except Exception:
            href = None
        try:
            locator.click(timeout=min(self.settings.timeout_ms, 10000))
            return True
        except Exception as exc:
            self.logger.warning("Clicking the next-page control failed: %s", exc)
        if href and not href.strip().lower().startswith(("#", "javascript:")):
            fallback = normalize_url(href, before_url, strip_fragment=True)
            if fallback:
                try:
                    goto_with_retry(
                        page,
                        fallback,
                        retries=1,
                        logger=self.logger,
                        sleeper=self.sleeper,
                    )
                    return True
                except NavigationError as nav_exc:
                    self.logger.warning("Fallback navigation to %s failed: %s", fallback, nav_exc)
        return False

    def _content_signature(self, page: Any) -> str:
        page_url = getattr(page, "url", "") or ""
        for selector in self.config.card.selectors:
            try:
                locator = page.locator(selector)
                count = locator.count()
                if count > 0:
                    first_html = locator.first.evaluate("el => el.outerHTML")
                    digest = hashlib.sha1(first_html.encode("utf-8", "ignore")).hexdigest()
                    return f"{page_url}|{count}|{digest}"
            except Exception:
                continue
        return page_url

    def _wait_for_content_change(
        self, page: Any, before_url: str, before_signature: str
    ) -> bool:
        timeout_ms = max(self.config.wait.card_timeout_ms, 3000)
        poll_ms = max(self.config.wait.poll_ms, SCROLL_POLL_FLOOR_MS)
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            current_url = getattr(page, "url", None)
            signature = self._content_signature(page)
            if current_url != before_url or signature != before_signature:
                self.logger.debug("Pagination click changed the page content.")
                self._settle(page)
                return True
            try:
                page.wait_for_timeout(poll_ms)
            except Exception:
                self.sleeper(poll_ms / 1000.0)
        self.logger.debug("Page content did not change within %d ms after clicking next.", timeout_ms)
        return False

    def _settle(self, page: Any) -> None:
        settle_ms = self.config.wait.settle_ms
        if settle_ms > 0:
            page.wait_for_timeout(settle_ms)

    # -- public API --------------------------------------------------------

    def scrape(self, request: ScrapeRequest) -> ScrapeResult:
        started_monotonic = time.monotonic()
        started_at = utc_now_iso()
        start_url = self.resolve_start_url(request)
        collector = ListingCollector(max_items=request.max_items)
        warnings: list[str] = []

        state_file = self._session_state_path()
        if self.config.session.requires_login and (state_file is None or not state_file.is_file()):
            warnings.append(
                f"No saved session found at {self.state_file_path()}. "
                f"Run `webscraper login {self.site_name}` first if login is required."
            )
            self.logger.warning("%s", warnings[-1])

        browser = self.browser or BrowserManager(self.settings, logger=self.logger)
        strategy = self.config.pagination.strategy

        with browser.session(state_file) as page:
            if strategy == "url":
                outcome = self._scrape_url_pagination(page, request, start_url, collector)
            elif strategy == "click":
                outcome = self._scrape_click_pagination(page, request, start_url, collector)
            elif strategy == "scroll":
                outcome = self._scrape_scroll(page, request, start_url, collector)
            elif strategy == "none":
                outcome = self._scrape_single(page, start_url, collector)
            else:
                raise ConfigError(
                    f"Unsupported pagination strategy {strategy!r} for site {self.site_name!r}."
                )

        if not collector.items:
            message = (
                "No listings were extracted. Check the search filters, session/login, "
                "blockers, and selectors in the site config."
            )
            warnings.append(message)
            self.logger.warning("%s", message)

        finished_at = utc_now_iso()
        duration = time.monotonic() - started_monotonic
        self.logger.info(
            "Finished %s: %d listing(s) from %d page(s) in %.1fs.",
            self.site_name,
            len(collector.items),
            outcome.pages_visited,
            duration,
        )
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
            duration_seconds=duration,
        )

    def login(
        self,
        state_file: Optional[str | Path] = None,
        prompt: Optional[Callable[[Path], None]] = None,
    ) -> Path:
        """Open a headed browser for manual login and persist the session."""
        login_url = self.config.session.login_url
        if not login_url:
            raise ConfigError(
                f"Site {self.site_name!r} does not define session.login_url; login is not supported."
            )
        target = Path(state_file) if state_file else self.state_file_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        settings = replace(self.settings, headless=False, save_session=True)
        browser = BrowserManager(settings, logger=self.logger)
        with browser.session(target) as page:
            goto_with_retry(page, login_url, retries=1, logger=self.logger, sleeper=self.sleeper)
            if prompt is not None:
                prompt(target)
            else:
                input(
                    f"Complete the login in the browser window, then press Enter "
                    f"to save the session to {target}..."
                )
        self.logger.info("Saved login session to %s", target)
        return target
