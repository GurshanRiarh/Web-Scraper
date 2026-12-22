"""Playwright browser lifecycle, session persistence and navigation helpers."""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

from .exceptions import DependencyError, NavigationError

try:  # pragma: no cover - the import is exercised whenever playwright is installed
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - allows offline parsing without playwright
    PLAYWRIGHT_AVAILABLE = False

    class PlaywrightError(Exception):
        """Placeholder used when Playwright is not installed."""

    class PlaywrightTimeoutError(PlaywrightError):
        """Placeholder used when Playwright is not installed."""

    sync_playwright = None  # type: ignore[assignment]


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
"""

DEFAULT_LAUNCH_ARGS: tuple[str, ...] = (
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
    "--disable-infobars",
)


@dataclass
class BrowserSettings:
    """Runtime options for the Chromium browser."""

    headless: bool = True
    slow_mo_ms: int = 0
    timeout_ms: int = 30000
    navigation_timeout_ms: int = 45000
    viewport_width: int = 1440
    viewport_height: int = 900
    locale: str = "en-US"
    timezone_id: Optional[str] = None
    user_agent: str = DEFAULT_USER_AGENT
    channel: Optional[str] = None
    executable_path: Optional[str] = None
    save_session: bool = True
    launch_args: tuple[str, ...] = DEFAULT_LAUNCH_ARGS


class BrowserManager:
    """Owns a Playwright Chromium instance and cookie/session state."""

    def __init__(
        self,
        settings: BrowserSettings,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.settings = settings
        self.logger = logger or logging.getLogger("webscraper.browser")
        self._playwright: Any = None
        self._browser: Any = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._browser is not None:
            return
        if not PLAYWRIGHT_AVAILABLE or sync_playwright is None:
            raise DependencyError(
                "Playwright is not installed. Install dependencies with "
                "`pip install -r requirements.txt` and then run "
                "`playwright install chromium`."
            )
        self._playwright = sync_playwright().start()
        try:
            launch_kwargs: dict[str, Any] = {
                "headless": self.settings.headless,
                "slow_mo": self.settings.slow_mo_ms,
                "args": list(self.settings.launch_args),
                "ignore_default_args": ["--enable-automation"],
            }
            if self.settings.channel:
                launch_kwargs["channel"] = self.settings.channel
            if self.settings.executable_path:
                launch_kwargs["executable_path"] = self.settings.executable_path
            self._browser = self._playwright.chromium.launch(**launch_kwargs)
        except Exception as exc:
            self.stop()
            raise NavigationError(
                f"Could not launch Chromium: {exc}. "
                "If the browser is missing, run `playwright install chromium`."
            ) from exc

    def stop(self) -> None:
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def __enter__(self) -> "BrowserManager":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    # -- contexts and sessions --------------------------------------------

    def _context_options(self, state_file: Optional[Path]) -> dict[str, Any]:
        options: dict[str, Any] = {
            "user_agent": self.settings.user_agent,
            "viewport": {
                "width": self.settings.viewport_width,
                "height": self.settings.viewport_height,
            },
            "locale": self.settings.locale,
            "java_script_enabled": True,
        }
        if self.settings.timezone_id:
            options["timezone_id"] = self.settings.timezone_id
        if state_file is not None and state_file.is_file() and state_file.stat().st_size > 0:
            options["storage_state"] = str(state_file)
        return options

    def _new_context(self, state_file: Optional[Path]) -> Any:
        options = self._context_options(state_file)
        try:
            context = self._browser.new_context(**options)
        except Exception as exc:
            if "storage_state" not in options:
                raise
            self.logger.warning(
                "Saved session %s could not be loaded (%s); starting a fresh session.",
                state_file,
                exc,
            )
            options.pop("storage_state", None)
            context = self._browser.new_context(**options)
        try:
            context.add_init_script(STEALTH_INIT_SCRIPT)
        except Exception:
            self.logger.debug("Could not register stealth init script.", exc_info=True)
        return context

    def _save_state(self, context: Any, state_file: Optional[Path]) -> None:
        if state_file is None or not self.settings.save_session:
            return
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            context.storage_state(path=str(state_file))
            self.logger.debug("Saved session state to %s", state_file)
        except Exception as exc:
            self.logger.warning("Could not save session state to %s: %s", state_file, exc)

    @contextmanager
    def session(self, state_file: str | Path | None = None) -> Iterator[Any]:
        """Yield a Playwright ``Page`` and tear down the browser afterwards.

        The browser is started automatically and stopped when the context
        exits.  When ``state_file`` is given, cookies/localStorage are loaded
        from it (if present) and written back on exit.
        """
        state_path = Path(state_file) if state_file else None
        if state_path is not None and state_path.is_file() and state_path.stat().st_size > 0:
            self.logger.debug("Loading saved browser session from %s", state_path)
        self.start()
        context = None
        try:
            context = self._new_context(state_path)
            page = context.new_page()
            page.set_default_timeout(self.settings.timeout_ms)
            page.set_default_navigation_timeout(self.settings.navigation_timeout_ms)
            yield page
        finally:
            if context is not None:
                self._save_state(context, state_path)
                try:
                    context.close()
                except Exception:
                    pass
            self.stop()


def goto_with_retry(
    page: Any,
    url: str,
    *,
    retries: int = 2,
    timeout_ms: Optional[int] = None,
    logger: Optional[logging.Logger] = None,
    sleeper: Any = time.sleep,
) -> None:
    """Navigate with bounded exponential backoff and clear error messages."""
    log = logger or logging.getLogger("webscraper.browser")
    last_error: Optional[BaseException] = None
    attempts = max(0, int(retries)) + 1
    for attempt in range(attempts):
        try:
            if attempt == 0:
                log.info("Loading %s", url)
            else:
                log.info("Retrying %s (attempt %d/%d)", url, attempt + 1, attempts)
            kwargs: dict[str, Any] = {"wait_until": "domcontentloaded"}
            if timeout_ms is not None:
                kwargs["timeout"] = timeout_ms
            page.goto(url, **kwargs)
            return
        except (PlaywrightTimeoutError, PlaywrightError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                delay = min(2.0 * (2 ** attempt), 10.0)
                log.warning(
                    "Navigation attempt %d/%d failed: %s; retrying in %.1fs.",
                    attempt + 1,
                    attempts,
                    exc,
                    delay,
                )
                sleeper(delay)
    raise NavigationError(
        f"Failed to load {url} after {attempts} attempt(s): {last_error}"
    )
