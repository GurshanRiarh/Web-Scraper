"""Generic data models shared by every site adapter."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, ClassVar, Iterable, Optional

from .exceptions import ValidationError


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _strip_for_key(url: str) -> str:
    return url.split("#", 1)[0].split("?", 1)[0].strip().lower()


@dataclass
class Listing:
    """A normalized listing extracted from a marketplace or classifieds site."""

    site: str
    title: str
    url: Optional[str] = None
    price: Optional[float] = None
    currency: Optional[str] = None
    price_raw: Optional[str] = None
    location: Optional[str] = None
    image: Optional[str] = None
    listed_at: Optional[str] = None
    listing_id: Optional[str] = None
    scraped_at: str = field(default_factory=utc_now_iso)
    extra: dict[str, Any] = field(default_factory=dict)

    CSV_FIELDS: ClassVar[tuple[str, ...]] = ()

    def __post_init__(self) -> None:
        self.title = (self.title or "").strip()

    def dedupe_key(self) -> str:
        """Return a stable key used to de-duplicate listings across pages."""
        if self.url:
            return f"url:{_strip_for_key(self.url)}"
        basis = json.dumps(
            [self.site, self.title, self.price, self.location],
            ensure_ascii=False,
        )
        return "hash:" + hashlib.sha1(basis.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["extra"] = self.extra or {}
        return data

    def to_csv_row(self) -> dict[str, str]:
        row: dict[str, str] = {}
        for name in self.csv_fields():
            value = getattr(self, name)
            if value is None:
                row[name] = ""
            elif name == "extra":
                row[name] = json.dumps(value, ensure_ascii=False, sort_keys=True) if value else ""
            elif isinstance(value, float):
                row[name] = f"{value:.2f}".rstrip("0").rstrip(".") if value != int(value) else str(int(value))
            else:
                row[name] = str(value)
        return row

    @classmethod
    def csv_fields(cls) -> tuple[str, ...]:
        return (
            "site",
            "title",
            "price",
            "currency",
            "price_raw",
            "location",
            "url",
            "image",
            "listed_at",
            "listing_id",
            "scraped_at",
            "extra",
        )


Listing.CSV_FIELDS = Listing.csv_fields()


@dataclass(frozen=True)
class ScrapeRequest:
    """User-facing description of a scrape job."""

    site: str
    query: Optional[str] = None
    location: Optional[str] = None
    url: Optional[str] = None
    max_items: int = 50
    max_pages: Optional[int] = None

    def __post_init__(self) -> None:
        if not self.url and not (self.query and self.query.strip()):
            raise ValidationError("Provide either --query or --url.")
        if self.max_items < 1:
            raise ValidationError("--max-items must be >= 1.")
        if self.max_pages is not None and self.max_pages < 1:
            raise ValidationError("--max-pages must be >= 1 when provided.")


@dataclass
class ScrapeResult:
    """Outcome of a scrape run."""

    site: str
    request: ScrapeRequest
    listings: list[Listing]
    start_url: str
    final_url: str
    pages_visited: int
    warnings: list[str] = field(default_factory=list)
    started_at: str = field(default_factory=utc_now_iso)
    finished_at: str = field(default_factory=utc_now_iso)
    duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "query": self.request.query,
            "location": self.request.location,
            "start_url": self.start_url,
            "final_url": self.final_url,
            "pages_visited": self.pages_visited,
            "count": len(self.listings),
            "warnings": list(self.warnings),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": round(self.duration_seconds, 3),
            "listings": [listing.to_dict() for listing in self.listings],
        }


class ListingCollector:
    """Ordered, de-duplicating, size-capped collector of listings."""

    def __init__(self, max_items: int) -> None:
        self.max_items = max_items
        self._items: list[Listing] = []
        self._seen: set[str] = set()

    @property
    def items(self) -> list[Listing]:
        return self._items

    @property
    def is_full(self) -> bool:
        return len(self._items) >= self.max_items

    def __len__(self) -> int:
        return len(self._items)

    def add(self, listing: Listing) -> bool:
        """Add a listing if new and under the cap. Returns True if added."""
        if self.is_full:
            return False
        key = listing.dedupe_key()
        if key in self._seen:
            return False
        self._seen.add(key)
        self._items.append(listing)
        return True

    def add_many(self, listings: Iterable[Listing]) -> int:
        added = 0
        for listing in listings:
            if self.is_full:
                break
            if self.add(listing):
                added += 1
        return added
