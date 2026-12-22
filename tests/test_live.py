"""Opt-in live-site smoke tests.

Enable with ``RUN_LIVE_TESTS=1``. Tests make a small real request per site,
write only to a temporary database/session directory, and are skipped on
access blocks or network failures so online instability stays distinct from
parser/config regressions.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from webscraper import cli
from webscraper.db import Database
from webscraper.exceptions import AccessBlockedError, ConfigError, NavigationError
from webscraper.http_client import HttpSettings
from webscraper.models import ScrapeRequest
from webscraper.sites.registry import canonical_site_name, create_scraper

MAX_ITEMS = 3
MAX_PAGES = 1


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_text(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _env_optional(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


RUN_LIVE_TESTS = _env_flag("RUN_LIVE_TESTS")


def _selected_sites() -> set[str] | None:
    raw = os.environ.get("LIVE_SITES", "").strip()
    if not raw:
        return None
    selected: set[str] = set()
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            selected.add(canonical_site_name(token))
        except ConfigError:
            selected.add(token.lower())
    return selected or None


SITE_CASES = [
    pytest.param(
        "facebook_marketplace",
        _env_text("LIVE_FACEBOOK_QUERY", "road bike"),
        _env_text("LIVE_FACEBOOK_LOCATION", "toronto"),
        id="facebook_marketplace",
    ),
    pytest.param(
        "ebay",
        _env_text("LIVE_EBAY_QUERY", "road bike"),
        _env_optional("LIVE_EBAY_LOCATION"),
        id="ebay",
    ),
    pytest.param(
        "craigslist",
        _env_text("LIVE_CRAIGSLIST_QUERY", "road bike"),
        _env_text("LIVE_CRAIGSLIST_LOCATION", "sfbay"),
        id="craigslist",
    ),
]

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not RUN_LIVE_TESTS,
        reason="live-site tests are opt-in; set RUN_LIVE_TESTS=1 to enable",
    ),
]


def _run_live_scrape(
    site: str,
    query: str,
    location: str | None,
    tmp_path: Path,
) -> dict[str, Any]:
    logger = logging.getLogger(f"test.live.{site}")
    settings = HttpSettings(save_session=False)
    session_dir = tmp_path / "sessions"
    db_path = tmp_path / "live.db"
    adapter = create_scraper(
        site,
        http_settings=settings,
        logger=logger,
        session_dir=session_dir,
    )
    request = ScrapeRequest(
        site=site,
        query=query,
        location=location,
        max_items=MAX_ITEMS,
        max_pages=MAX_PAGES,
    )
    start_url = adapter.resolve_start_url(request)
    assert start_url.startswith(("http://", "https://"))

    with Database(db_path) as db:
        query_id = db.ensure_query(
            site=site,
            query=query,
            location=location or "",
            max_items=MAX_ITEMS,
            max_pages=MAX_PAGES,
        )
        row = db.get_query(query_id)
        assert row is not None
        try:
            outcome = cli._execute_query(
                db,
                row,
                logger=logger,
                http_settings=settings,
                session_dir=session_dir,
                adapter=adapter,
            )
        except AccessBlockedError as exc:
            pytest.skip(f"{site} blocked the live request: {exc}")
        except NavigationError as exc:
            pytest.skip(f"{site} live request failed at the network layer: {exc}")

        stored = db.list_listings(query_id=query_id, limit=100)
        stats = db.stats()
        runs = db.list_runs(limit=5, query_id=query_id)
        query_rows = [item for item in db.list_queries() if item["id"] == query_id]
        session_files = (
            [path for path in session_dir.rglob("*") if path.is_file()]
            if session_dir.exists()
            else []
        )

    return {
        "outcome": outcome,
        "stored": stored,
        "stats": stats,
        "runs": runs,
        "query": query_rows[0],
        "start_url": start_url,
        "session_files": session_files,
    }


@pytest.mark.parametrize("site,query,location", SITE_CASES)
def test_live_site_scrape(
    site: str,
    query: str,
    location: str | None,
    tmp_path: Path,
) -> None:
    selected = _selected_sites()
    if selected is not None and site not in selected:
        pytest.skip(f"{site} not selected by LIVE_SITES")

    data = _run_live_scrape(site, query, location, tmp_path)
    outcome = data["outcome"]
    result = outcome.result
    stored = data["stored"]
    runs = data["runs"]
    query_row = data["query"]

    assert result.site == site
    assert result.pages_visited >= 1
    assert result.pages_visited <= MAX_PAGES
    assert result.listings, (
        f"{site} returned no live listings for {query!r} at {data['start_url']}; "
        f"final_url={result.final_url!r}, warnings={list(result.warnings)!r}"
    )
    assert len(result.listings) <= MAX_ITEMS

    keys = [listing.dedupe_key() for listing in result.listings]
    assert len(keys) == len(set(keys))

    for listing in result.listings:
        assert listing.site == site
        assert listing.title.strip()
        assert listing.url and listing.url.startswith(("http://", "https://"))

    assert outcome.new_listings == len(result.listings)
    assert outcome.updated_listings == 0
    assert data["stats"]["listings"] == len(result.listings)
    assert len(stored) == len(result.listings)
    assert {item["url"] for item in stored} == {listing.url for listing in result.listings}

    assert runs
    assert runs[0]["id"] == outcome.run_id
    assert runs[0]["site"] == site
    assert runs[0]["status"] == "success"
    assert runs[0]["error"] is None
    assert runs[0]["listings_found"] == len(result.listings)
    assert runs[0]["pages_visited"] == result.pages_visited

    assert query_row["last_status"] == "success"
    assert query_row["listing_count"] == len(result.listings)
    assert data["session_files"] == []

    print(
        f"{site}: {len(result.listings)} listing(s) from {result.pages_visited} page(s); "
        f"first={result.listings[0].title!r}"
    )
