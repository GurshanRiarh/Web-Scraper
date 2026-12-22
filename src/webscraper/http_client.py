"""HTTP transport built on ``curl_cffi`` with browser TLS impersonation.

There is no browser automation and no headless browser.  Requests use
``curl_cffi``'s browser impersonation profiles (TLS/JA3, HTTP/2 settings and
matching default headers) so traffic looks like a normal browser HTTP session
rather than a Python HTTP library.  No client can guarantee that a site will
never challenge it; this module provides realistic headers, cookie persistence,
warm-up navigation, optional proxies, and sane pacing without claiming
undetectability.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from .cookies import (
    cookie_from_record,
    cookie_to_record,
    load_session_file,
    save_session_file,
)
from .exceptions import ConfigError, DependencyError, NavigationError

try:  # pragma: no cover - dependency is required for live scraping
    from curl_cffi import requests as curl_requests

    CURL_CFFI_AVAILABLE = True
except ImportError:  # pragma: no cover
    curl_requests = None  # type: ignore[assignment]
    CURL_CFFI_AVAILABLE = False


DEFAULT_IMPERSONATE = "chrome"
DEFAULT_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class HttpSettings:
    """Runtime overrides applied on top of per-site HTTP configuration."""

    impersonate: Optional[str] = None
    timeout_s: Optional[float] = None
    proxy: Optional[str] = None
    save_session: bool = True


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response consumed by the scraping engine."""

    url: str
    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)
    history_urls: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300


class HttpClient:
    """Persistent HTTP session with browser impersonation and cookie jar."""

    def __init__(
        self,
        *,
        impersonate: str = DEFAULT_IMPERSONATE,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        proxy: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        session_file: Optional[str | Path] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        if not CURL_CFFI_AVAILABLE or curl_requests is None:
            raise DependencyError(
                "curl_cffi is not installed. Install dependencies with "
                "`pip install -r requirements.txt` (or `pip install curl_cffi`)."
            )
        self.logger = logger or logging.getLogger("webscraper.http")
        self.impersonate = impersonate or DEFAULT_IMPERSONATE
        self.timeout_s = float(timeout_s)
        self.proxy = proxy
        self.session_file = Path(session_file) if session_file else None
        self._warmed_hosts: set[str] = set()

        try:
            self._session = curl_requests.Session(impersonate=self.impersonate)
        except Exception as exc:
            raise ConfigError(
                f"Invalid HTTP impersonation profile {self.impersonate!r}: {exc}. "
                "Use a curl_cffi profile such as chrome, firefox, safari or edge."
            ) from exc
        if headers:
            self._session.headers.update({str(key): str(value) for key, value in headers.items()})
        if self.session_file is not None:
            self.load_cookies(self.session_file)

    # -- cookies -----------------------------------------------------------

    def cookie_records(self) -> list[dict[str, Any]]:
        try:
            jar = self._session.cookies.jar
            return [cookie_to_record(cookie) for cookie in jar]
        except Exception:
            return []

    def load_cookies(self, path: str | Path) -> int:
        try:
            records = load_session_file(path)
        except Exception as exc:
            self.logger.warning(
                "Could not load saved session %s (%s); continuing with a fresh session.",
                path,
                exc,
            )
            return 0
        return self.set_cookies(records)

    def set_cookies(self, records: list[dict[str, Any]]) -> int:
        applied = 0
        for record in records:
            try:
                cookie = cookie_from_record(record)
            except Exception as exc:
                self.logger.debug("Skipping invalid cookie record: %s", exc)
                continue
            try:
                self._session.cookies.jar.set_cookie(cookie)
                applied += 1
            except Exception as exc:
                self.logger.debug("Could not set cookie %r: %s", record.get("name"), exc)
        self.logger.debug("Loaded %d cookie(s) into the HTTP session.", applied)
        return applied

    def save_cookies(self, path: str | Path) -> Path:
        return save_session_file(path, self.cookie_records())

    # -- requests ----------------------------------------------------------

    def _fetch_once(self, url: str, referer: Optional[str] = None) -> HttpResponse:
        kwargs: dict[str, Any] = {
            "timeout": self.timeout_s,
            "allow_redirects": True,
        }
        if referer:
            kwargs["referer"] = referer
        if self.proxy:
            kwargs["proxy"] = self.proxy
        try:
            response = self._session.get(url, **kwargs)
        except Exception as exc:
            raise NavigationError(f"HTTP request failed for {url}: {exc}") from exc
        final_url = str(getattr(response, "url", "") or url)
        status = int(getattr(response, "status_code", 0) or 0)
        text = getattr(response, "text", "") or ""
        headers: dict[str, str] = {}
        try:
            headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
        except Exception:
            headers = {}
        history: tuple[str, ...] = ()
        try:
            history = tuple(str(item.url) for item in (response.history or []))
        except Exception:
            history = ()
        return HttpResponse(
            url=final_url,
            status_code=status,
            text=text,
            headers=headers,
            history_urls=history,
        )

    def warmup(self, url: str) -> bool:
        """Visit a site's landing page once per host before search requests."""
        host = urlsplit(url).netloc.lower()
        if not host or host in self._warmed_hosts:
            return False
        self._warmed_hosts.add(host)
        try:
            response = self._fetch_once(url)
            self.logger.debug(
                "Warm-up request to %s returned HTTP %s.", url, response.status_code
            )
            return response.ok
        except Exception as exc:
            self.logger.debug("Warm-up request to %s failed: %s", url, exc)
            return False

    def fetch(
        self,
        url: str,
        *,
        referer: Optional[str] = None,
        warmup_url: Optional[str] = None,
    ) -> HttpResponse:
        if warmup_url:
            self.warmup(warmup_url)
        return self._fetch_once(url, referer=referer)

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass


def build_http_client(
    *,
    impersonate: str = DEFAULT_IMPERSONATE,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    headers: Optional[Mapping[str, str]] = None,
    settings: Optional[HttpSettings] = None,
    logger: Optional[logging.Logger] = None,
    session_file: Optional[str | Path] = None,
) -> HttpClient:
    runtime = settings or HttpSettings()
    return HttpClient(
        impersonate=runtime.impersonate or impersonate,
        timeout_s=runtime.timeout_s or timeout_s,
        proxy=runtime.proxy,
        headers=headers,
        session_file=session_file,
        logger=logger,
    )
