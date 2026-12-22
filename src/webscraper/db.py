"""SQLite persistence for queries, listings, runs and price history.

The database is a normal SQLite file (default ``data/webscraper.db``) opened in
WAL mode so external tools and the local web UI can read while a scrape is
writing.  Each listing is committed as soon as it is parsed, so data becomes
visible incrementally during long or looping runs.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence
from urllib.parse import urlsplit

from .exceptions import ValidationError
from .models import Listing, utc_now_iso

DEFAULT_DB_ENV = "WEBSCRAPER_DB"
DEFAULT_DB_PATH = Path("data") / "webscraper.db"

DB_EXPORT_FIELDS: tuple[str, ...] = (
    "id",
    "site",
    "title",
    "url",
    "price",
    "currency",
    "price_raw",
    "location",
    "image",
    "listed_at",
    "listing_id",
    "scraped_at",
    "first_seen_at",
    "last_seen_at",
    "domain",
    "extra",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL,
    query TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    max_items INTEGER NOT NULL DEFAULT 50,
    max_pages INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_run_at TEXT,
    last_status TEXT,
    last_error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_queries_identity
    ON queries(site, query COLLATE NOCASE, location COLLATE NOCASE, url);

CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT,
    price REAL,
    currency TEXT,
    price_raw TEXT,
    location TEXT,
    image TEXT,
    listed_at TEXT,
    listing_id TEXT,
    scraped_at TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(site, dedupe_key)
);
CREATE INDEX IF NOT EXISTS idx_listings_site ON listings(site);
CREATE INDEX IF NOT EXISTS idx_listings_last_seen ON listings(last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_listings_price ON listings(price);

CREATE TABLE IF NOT EXISTS query_listings (
    query_id INTEGER NOT NULL REFERENCES queries(id) ON DELETE CASCADE,
    listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (query_id, listing_id)
);
CREATE INDEX IF NOT EXISTS idx_query_listings_listing ON query_listings(listing_id);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    price REAL,
    currency TEXT,
    price_raw TEXT,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_history_listing ON price_history(listing_id, observed_at);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query_id INTEGER REFERENCES queries(id) ON DELETE SET NULL,
    site TEXT NOT NULL,
    query TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    pages_visited INTEGER NOT NULL DEFAULT 0,
    listings_found INTEGER NOT NULL DEFAULT 0,
    listings_new INTEGER NOT NULL DEFAULT 0,
    listings_updated INTEGER NOT NULL DEFAULT 0,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_query ON runs(query_id, started_at DESC);
"""


def default_db_path() -> Path:
    env = os.environ.get(DEFAULT_DB_ENV)
    if env:
        return Path(env).expanduser()
    return DEFAULT_DB_PATH


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class Database:
    """Thin SQLite data-access layer with incremental listing writes."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_db_path()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        if str(self.path) != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self.conn:
            self.conn.executescript(SCHEMA)

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {key: row[key] for key in row.keys()}

    # -- queries -----------------------------------------------------------

    def ensure_query(
        self,
        *,
        site: str,
        query: Optional[str] = None,
        location: Optional[str] = None,
        url: Optional[str] = None,
        max_items: int = 50,
        max_pages: Optional[int] = None,
    ) -> int:
        site = (site or "").strip().lower()
        if not site:
            raise ValidationError("Query site is required.")
        query = (query or "").strip()
        location = (location or "").strip()
        url = (url or "").strip()
        if not query and not url:
            raise ValidationError("A query must include a query string or a URL.")
        if max_items < 1:
            raise ValidationError("max_items must be >= 1.")
        if max_pages is not None and max_pages < 1:
            raise ValidationError("max_pages must be >= 1 when provided.")
        now = utc_now_iso()
        with self.conn:
            row = self.conn.execute(
                "SELECT id FROM queries WHERE site = ? AND query = ? COLLATE NOCASE "
                "AND location = ? COLLATE NOCASE AND url = ?",
                (site, query, location, url),
            ).fetchone()
            if row is not None:
                self.conn.execute(
                    "UPDATE queries SET max_items = ?, max_pages = ?, active = 1, "
                    "updated_at = ? WHERE id = ?",
                    (max_items, max_pages, now, row["id"]),
                )
                return int(row["id"])
            cursor = self.conn.execute(
                "INSERT INTO queries (site, query, location, url, max_items, max_pages, "
                "active, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (site, query, location, url, max_items, max_pages, now, now),
            )
            return int(cursor.lastrowid)

    def get_query(self, query_id: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM queries WHERE id = ?", (query_id,)).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def list_queries(
        self, *, active_only: bool = False, site: Optional[str] = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("q.active = 1")
        if site:
            clauses.append("q.site = ?")
            params.append(site.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"""
            SELECT q.*,
                   (SELECT COUNT(*) FROM query_listings ql WHERE ql.query_id = q.id) AS listing_count
            FROM queries q
            {where}
            ORDER BY q.id ASC
            """,
            params,
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def set_query_active(self, query_id: int, active: bool) -> bool:
        with self.conn:
            cursor = self.conn.execute(
                "UPDATE queries SET active = ?, updated_at = ? WHERE id = ?",
                (1 if active else 0, utc_now_iso(), query_id),
            )
            return cursor.rowcount > 0

    def remove_query(self, query_id: int) -> bool:
        with self.conn:
            cursor = self.conn.execute("DELETE FROM queries WHERE id = ?", (query_id,))
            return cursor.rowcount > 0

    def update_query_status(
        self,
        query_id: int,
        *,
        status: str,
        error: Optional[str] = None,
        run_at: Optional[str] = None,
    ) -> None:
        now = run_at or utc_now_iso()
        with self.conn:
            self.conn.execute(
                "UPDATE queries SET last_run_at = ?, last_status = ?, last_error = ?, "
                "updated_at = ? WHERE id = ?",
                (now, status, error, now, query_id),
            )

    # -- runs --------------------------------------------------------------

    def start_run(
        self,
        query_id: int,
        *,
        site: str,
        query: str = "",
        location: str = "",
        url: str = "",
        started_at: Optional[str] = None,
    ) -> int:
        now = started_at or utc_now_iso()
        with self.conn:
            cursor = self.conn.execute(
                "INSERT INTO runs (query_id, site, query, location, url, started_at, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'running')",
                (query_id, site, query, location, url, now),
            )
            return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        pages_visited: int = 0,
        listings_found: int = 0,
        listings_new: int = 0,
        listings_updated: int = 0,
        warnings: Sequence[str] = (),
        error: Optional[str] = None,
        finished_at: Optional[str] = None,
    ) -> None:
        now = finished_at or utc_now_iso()
        with self.conn:
            self.conn.execute(
                "UPDATE runs SET finished_at = ?, status = ?, pages_visited = ?, "
                "listings_found = ?, listings_new = ?, listings_updated = ?, "
                "warnings_json = ?, error = ? WHERE id = ?",
                (
                    now,
                    status,
                    pages_visited,
                    listings_found,
                    listings_new,
                    listings_updated,
                    json.dumps(list(warnings), ensure_ascii=False),
                    error,
                    run_id,
                ),
            )

    def list_runs(self, limit: int = 20, query_id: Optional[int] = None) -> list[dict[str, Any]]:
        params: list[Any] = []
        where = ""
        if query_id is not None:
            where = "WHERE query_id = ?"
            params.append(query_id)
        params.append(max(1, limit))
        rows = self.conn.execute(
            f"SELECT * FROM runs {where} ORDER BY id DESC LIMIT ?", params
        ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            data = self._row_to_dict(row)
            try:
                data["warnings"] = json.loads(data.pop("warnings_json") or "[]")
            except json.JSONDecodeError:
                data["warnings"] = []
            results.append(data)
        return results

    # -- listings ----------------------------------------------------------

    def record_listing(
        self, query_id: int, listing: Listing, *, now: Optional[str] = None
    ) -> bool:
        """Insert or refresh a listing and link it to ``query_id``.

        Returns ``True`` if the listing row is new, ``False`` if it was updated.
        Committed immediately so database readers see progress live.
        """
        observed_at = now or utc_now_iso()
        dedupe_key = listing.dedupe_key()
        extra_json = json.dumps(listing.extra or {}, ensure_ascii=False, sort_keys=True)
        is_new = False
        with self.conn:
            existing = self.conn.execute(
                "SELECT id, price, currency, price_raw FROM listings "
                "WHERE site = ? AND dedupe_key = ?",
                (listing.site, dedupe_key),
            ).fetchone()
            if existing is None:
                cursor = self.conn.execute(
                    """
                    INSERT INTO listings (
                        site, dedupe_key, title, url, price, currency, price_raw,
                        location, image, listed_at, listing_id, scraped_at,
                        first_seen_at, last_seen_at, extra_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        listing.site,
                        dedupe_key,
                        listing.title,
                        listing.url,
                        listing.price,
                        listing.currency,
                        listing.price_raw,
                        listing.location,
                        listing.image,
                        listing.listed_at,
                        listing.listing_id,
                        listing.scraped_at,
                        observed_at,
                        observed_at,
                        extra_json,
                    ),
                )
                listing_row_id = int(cursor.lastrowid)
                is_new = True
                self.conn.execute(
                    "INSERT INTO price_history (listing_id, price, currency, price_raw, observed_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        listing_row_id,
                        listing.price,
                        listing.currency,
                        listing.price_raw,
                        observed_at,
                    ),
                )
            else:
                listing_row_id = int(existing["id"])
                price_changed = (
                    existing["price"] != listing.price
                    or existing["currency"] != listing.currency
                    or existing["price_raw"] != listing.price_raw
                )
                self.conn.execute(
                    """
                    UPDATE listings SET
                        title = ?, url = ?, price = ?, currency = ?, price_raw = ?,
                        location = ?, image = ?, listed_at = ?, listing_id = ?,
                        scraped_at = ?, last_seen_at = ?, extra_json = ?
                    WHERE id = ?
                    """,
                    (
                        listing.title,
                        listing.url,
                        listing.price,
                        listing.currency,
                        listing.price_raw,
                        listing.location,
                        listing.image,
                        listing.listed_at,
                        listing.listing_id,
                        listing.scraped_at,
                        observed_at,
                        extra_json,
                        listing_row_id,
                    ),
                )
                if price_changed:
                    self.conn.execute(
                        "INSERT INTO price_history (listing_id, price, currency, price_raw, observed_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            listing_row_id,
                            listing.price,
                            listing.currency,
                            listing.price_raw,
                            observed_at,
                        ),
                    )

            self.conn.execute(
                """
                INSERT INTO query_listings (query_id, listing_id, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(query_id, listing_id) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at
                """,
                (query_id, listing_row_id, observed_at, observed_at),
            )
        return is_new

    @staticmethod
    def _listing_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = {key: row[key] for key in row.keys()}
        raw_extra = data.pop("extra_json", "{}")
        try:
            data["extra"] = json.loads(raw_extra or "{}")
        except json.JSONDecodeError:
            data["extra"] = {}
        raw_url = data.get("url") or ""
        try:
            data["domain"] = urlsplit(raw_url).netloc.lower() or None
        except ValueError:
            data["domain"] = None
        return data

    def list_listings(
        self,
        *,
        site: Optional[str] = None,
        query_id: Optional[int] = None,
        search: Optional[str] = None,
        min_price: Optional[float] = None,
        max_price: Optional[float] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if site:
            clauses.append("l.site = ?")
            params.append(site.strip().lower())
        if query_id is not None:
            clauses.append(
                "l.id IN (SELECT listing_id FROM query_listings WHERE query_id = ?)"
            )
            params.append(query_id)
        if search:
            pattern = f"%{_escape_like(search.strip())}%"
            clauses.append(
                "(l.title LIKE ? ESCAPE '\\' OR IFNULL(l.location, '') LIKE ? ESCAPE '\\' "
                "OR IFNULL(l.price_raw, '') LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])
        if min_price is not None:
            clauses.append("l.price IS NOT NULL AND l.price >= ?")
            params.append(float(min_price))
        if max_price is not None:
            clauses.append("l.price IS NOT NULL AND l.price <= ?")
            params.append(float(max_price))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([max(1, limit), max(0, offset)])
        rows = self.conn.execute(
            f"SELECT l.* FROM listings l {where} "
            "ORDER BY l.last_seen_at DESC, l.id DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
        return [self._listing_dict(row) for row in rows]

    def count_listings(
        self,
        *,
        site: Optional[str] = None,
        query_id: Optional[int] = None,
        search: Optional[str] = None,
        min_price: Optional[float] = None,
        max_price: Optional[float] = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if site:
            clauses.append("l.site = ?")
            params.append(site.strip().lower())
        if query_id is not None:
            clauses.append(
                "l.id IN (SELECT listing_id FROM query_listings WHERE query_id = ?)"
            )
            params.append(query_id)
        if search:
            pattern = f"%{_escape_like(search.strip())}%"
            clauses.append(
                "(l.title LIKE ? ESCAPE '\\' OR IFNULL(l.location, '') LIKE ? ESCAPE '\\' "
                "OR IFNULL(l.price_raw, '') LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])
        if min_price is not None:
            clauses.append("l.price IS NOT NULL AND l.price >= ?")
            params.append(float(min_price))
        if max_price is not None:
            clauses.append("l.price IS NOT NULL AND l.price <= ?")
            params.append(float(max_price))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self.conn.execute(f"SELECT COUNT(*) AS n FROM listings l {where}", params).fetchone()
        return int(row["n"]) if row is not None else 0

    def price_history(self, listing_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM price_history WHERE listing_id = ? ORDER BY id ASC",
            (listing_id,),
        ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    # -- summaries ---------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        queries = self.conn.execute("SELECT COUNT(*) AS n FROM queries").fetchone()["n"]
        active = self.conn.execute(
            "SELECT COUNT(*) AS n FROM queries WHERE active = 1"
        ).fetchone()["n"]
        listings = self.conn.execute("SELECT COUNT(*) AS n FROM listings").fetchone()["n"]
        runs = self.conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"]
        last_run = self.conn.execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return {
            "database": str(self.path),
            "queries": int(queries),
            "active_queries": int(active),
            "listings": int(listings),
            "runs": int(runs),
            "last_run": self._row_to_dict(last_run) if last_run is not None else None,
        }

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.conn:
            yield self.conn
