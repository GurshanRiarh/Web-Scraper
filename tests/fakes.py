"""HTTP fetcher test doubles for exercising the scraping engine offline."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from webscraper.http_client import HttpResponse

Responder = Callable[[str, Optional[str], Optional[str]], Any]


@dataclass
class FetchCall:
    url: str
    referer: Optional[str] = None
    warmup_url: Optional[str] = None


def make_response(
    html: str = "",
    *,
    url: str = "",
    status_code: int = 200,
    headers: Optional[Mapping[str, str]] = None,
) -> HttpResponse:
    return HttpResponse(
        url=url,
        status_code=status_code,
        text=html,
        headers=dict(headers or {}),
    )


class FakeFetcher:
    """Fake ``HttpClient`` compatible object.

    ``pages`` maps a URL to one of:

    * an HTML string -> 200 response
    * an :class:`HttpResponse`
    * a list of either (consumed in order, for retry tests)
    * an ``Exception`` instance (raised)
    * a callable taking the URL (returns any of the above)

    ``responder(url, referer, warmup_url)`` can instead compute a response.
    """

    def __init__(
        self,
        pages: Optional[Mapping[str, Any]] = None,
        *,
        default: Any = None,
        responder: Optional[Responder] = None,
    ) -> None:
        self.pages = dict(pages or {})
        self.default = default
        self.responder = responder
        self.calls: list[FetchCall] = []
        self.saved_paths: list[Path] = []
        self.closed = False

    def _resolve(
        self, url: str, referer: Optional[str], warmup_url: Optional[str]
    ) -> Any:
        if self.responder is not None:
            return self.responder(url, referer, warmup_url)
        if url in self.pages:
            spec = self.pages[url]
        elif self.default is not None:
            spec = self.default
        else:
            raise AssertionError(f"FakeFetcher received an unexpected URL: {url}")
        if isinstance(spec, list):
            if not spec:
                raise AssertionError(f"FakeFetcher response list exhausted for {url}")
            spec = spec.pop(0)
        if callable(spec):
            spec = spec(url)
        return spec

    def fetch(
        self,
        url: str,
        *,
        referer: Optional[str] = None,
        warmup_url: Optional[str] = None,
    ) -> HttpResponse:
        self.calls.append(FetchCall(url=url, referer=referer, warmup_url=warmup_url))
        spec = self._resolve(url, referer, warmup_url)
        if isinstance(spec, BaseException):
            raise spec
        if isinstance(spec, HttpResponse):
            if not spec.url:
                return replace(spec, url=url)
            return spec
        if spec is None:
            raise AssertionError(f"FakeFetcher got None for {url}")
        return HttpResponse(url=url, status_code=200, text=str(spec), headers={})

    def save_cookies(self, path: Any) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"saved_at": "", "cookies": []}\n', encoding="utf-8")
        self.saved_paths.append(target)
        return target

    def close(self) -> None:
        self.closed = True
