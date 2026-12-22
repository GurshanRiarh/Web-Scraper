"""Browser/page test doubles for exercising the scraping engine offline."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from bs4 import Tag

from webscraper.selector import make_soup


class FakeElement:
    def __init__(
        self,
        html: str,
        attrs: Optional[dict[str, str]] = None,
        *,
        visible: bool = True,
        disabled: bool = False,
        on_click: Optional[Callable[[], None]] = None,
    ) -> None:
        self.html = html
        self.attrs = attrs or {}
        self.visible = visible
        self.disabled = disabled
        self.on_click = on_click


class FakeLocator:
    def __init__(self, elements: list[FakeElement], page: "FakePage") -> None:
        self.elements = list(elements)
        self.page = page

    @property
    def first(self) -> "FakeLocator":
        return FakeLocator(self.elements[:1], self.page)

    def nth(self, index: int) -> "FakeLocator":
        return FakeLocator(self.elements[index : index + 1], self.page)

    def count(self) -> int:
        return len(self.elements)

    def is_visible(self) -> bool:
        return bool(self.elements) and self.elements[0].visible

    def get_attribute(self, name: str) -> Optional[str]:
        if not self.elements:
            return None
        return self.elements[0].attrs.get(name)

    def evaluate(self, script: str, arg: Any = None) -> Any:
        if not self.elements:
            return None
        element = self.elements[0]
        if "outerHTML" in script:
            return element.html
        if "closest" in script or "aria-disabled" in script:
            return element.disabled
        return None

    def evaluate_all(self, script: str) -> list[str]:
        if "outerHTML" in script:
            return [element.html for element in self.elements]
        return []

    def click(self, timeout: Optional[int] = None) -> None:
        if not self.elements:
            raise RuntimeError("FakeLocator has no elements to click.")
        handler = self.elements[0].on_click
        if handler is None:
            raise RuntimeError("No click handler registered for this fake element.")
        handler()


class FakePage:
    def __init__(
        self,
        html_for: Callable[[str], str],
        *,
        click_handlers: Optional[dict[str, Callable[[], None]]] = None,
        on_scroll: Optional[Callable[["FakePage"], None]] = None,
        url: str = "about:blank",
    ) -> None:
        self.html_for = html_for
        self.click_handlers = click_handlers or {}
        self.on_scroll = on_scroll
        self.url = url
        self.html = ""
        self.goto_calls: list[str] = []
        self.wait_calls: list[int] = []
        self.evaluate_calls: list[tuple[str, Any]] = []
        self.scroll_calls = 0

    def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append(url)
        self.url = url
        self.html = self.html_for(url)

    def wait_for_timeout(self, ms: int) -> None:
        self.wait_calls.append(ms)

    def evaluate(self, script: str, arg: Any = None) -> Any:
        self.evaluate_calls.append((script, arg))
        if "scrollBy" in script:
            self.scroll_calls += 1
            if self.on_scroll is not None:
                self.on_scroll(self)
        return None

    def locator(self, selector: str) -> FakeLocator:
        elements = self._select(selector)
        handler = self.click_handlers.get(selector)
        if handler is not None:
            for element in elements:
                element.on_click = handler
        return FakeLocator(elements, self)

    def _select(self, selector: str) -> list[FakeElement]:
        try:
            soup = make_soup(self.html)
            nodes = soup.select(selector)
        except Exception:
            return []
        return [self._element_from_tag(node) for node in nodes]

    @staticmethod
    def _element_from_tag(node: Tag) -> FakeElement:
        attrs: dict[str, str] = {}
        for key in ("href", "class", "aria-disabled", "disabled", "src", "data-src", "role"):
            value = node.get(key)
            if value is None:
                continue
            attrs[key] = " ".join(value) if isinstance(value, list) else str(value)
        disabled = attrs.get("aria-disabled", "").lower() == "true" or "disabled" in attrs
        return FakeElement(html=str(node), attrs=attrs, disabled=disabled)


class FakeBrowser:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.state_files: list[Any] = []

    @contextmanager
    def session(self, state_file: Any = None) -> Iterator[FakePage]:
        self.state_files.append(state_file)
        yield self.page
