"""Tests for the SQLite persistence layer."""

from __future__ import annotations

from pathlib import Path

import pytest

from webscraper.db import Database, default_db_path
from webscraper.exceptions import ValidationError
from webscraper.models import Listing


def make_listing(**overrides) -> Listing:
    data = dict(
        site="ebay",
        title="Trek Road Bike",
        url="https://www.ebay.ca/itm/12345?hash=abc",
        price=500.0,
        currency="CAD",
        price_raw="C$500",
        location="Toronto, ON",
        image="https://img.example/1.jpg",
        listed_at="2d left",
        listing_id="12345",
        extra={"condition": "used"},
    )
    data.update(overrides)
    return Listing(**data)


def test_default_db_path_env(monkeypatch, tmp_path):
    monkeypatch.delenv("WEBSCRAPER_DB", raising=False)
    assert default_db_path() == Path("data") / "webscraper.db"
    custom = tmp_path / "custom.db"
    monkeypatch.setenv("WEBSCRAPER_DB", str(custom))
    assert default_db_path() == custom


def test_file_database_uses_wal_and_persists(tmp_path):
    path = tmp_path / "nested" / "test.db"
    db = Database(path)
    try:
        assert path.is_file()
        journal = db.conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal).lower() == "wal"
        qid = db.ensure_query(site="ebay", query="road bike", location="", max_items=10)
        db.record_listing(qid, make_listing())
    finally:
        db.close()

    reopened = Database(path)
    try:
        assert reopened.stats()["listings"] == 1
        assert reopened.get_query(qid)["query"] == "road bike"
        assert reopened.list_queries()[0]["listing_count"] == 1
    finally:
        reopened.close()


def test_memory_database_does_not_create_files():
    db = Database(":memory:")
    try:
        assert db.stats()["listings"] == 0
    finally:
        db.close()


def test_ensure_query_identity_and_validation():
    with Database(":memory:") as db:
        qid = db.ensure_query(
            site=" ebay ",
            query="  Road Bike ",
            location=" Toronto ",
            max_items=10,
            max_pages=2,
        )
        same = db.ensure_query(
            site="EBAY",
            query="road bike",
            location="TORONTO",
            max_items=25,
            max_pages=4,
        )
        assert qid == same
        row = db.get_query(qid)
        assert row["site"] == "ebay"
        assert row["query"] == "Road Bike"
        assert row["location"] == "Toronto"
        assert row["max_items"] == 25
        assert row["max_pages"] == 4
        assert row["active"] == 1

        # A URL query is stored separately from a text query.
        url_id = db.ensure_query(site="ebay", url="https://www.ebay.ca/sch/i.html?_nkw=x")
        assert url_id != qid
        assert db.get_query(url_id)["url"].startswith("https://www.ebay.ca/")

        for kwargs in (
            {"site": "", "query": "x"},
            {"site": "ebay", "query": "   "},
            {"site": "ebay", "query": "x", "max_items": 0},
            {"site": "ebay", "query": "x", "max_pages": 0},
        ):
            with pytest.raises(ValidationError):
                db.ensure_query(**kwargs)


def test_ensure_query_reactivates_existing_query():
    with Database(":memory:") as db:
        qid = db.ensure_query(site="ebay", query="bike")
        assert db.set_query_active(qid, False) is True
        assert db.get_query(qid)["active"] == 0
        again = db.ensure_query(site="ebay", query="bike", max_items=9)
        assert again == qid
        row = db.get_query(qid)
        assert row["active"] == 1
        assert row["max_items"] == 9


def test_list_queries_filters_and_counts():
    with Database(":memory:") as db:
        q_ebay = db.ensure_query(site="ebay", query="bike")
        q_cl = db.ensure_query(site="craigslist", query="bike", location="sfbay")
        db.set_query_active(q_cl, False)
        db.record_listing(q_ebay, make_listing())

        all_rows = db.list_queries()
        assert [row["id"] for row in all_rows] == [q_ebay, q_cl]
        assert db.list_queries(active_only=True)[0]["id"] == q_ebay
        assert len(db.list_queries(active_only=True)) == 1
        assert [row["id"] for row in db.list_queries(site="craigslist")] == [q_cl]
        assert db.list_queries()[0]["listing_count"] == 1
        assert db.list_queries()[1]["listing_count"] == 0


def test_set_active_remove_and_cascade():
    with Database(":memory:") as db:
        qid = db.ensure_query(site="ebay", query="bike")
        run_id = db.start_run(qid, site="ebay", query="bike")
        db.record_listing(qid, make_listing())
        assert db.set_query_active(999, True) is False
        assert db.remove_query(999) is False
        assert db.remove_query(qid) is True
        assert db.get_query(qid) is None
        assert db.list_listings() and len(db.list_listings()) == 1
        assert db.list_runs()[0]["id"] == run_id
        assert db.list_runs()[0]["query_id"] is None
        assert db.stats()["queries"] == 0


def test_update_query_status():
    with Database(":memory:") as db:
        qid = db.ensure_query(site="ebay", query="bike")
        db.update_query_status(qid, status="error", error="boom", run_at="2026-01-01T00:00:00Z")
        row = db.get_query(qid)
        assert row["last_status"] == "error"
        assert row["last_error"] == "boom"
        assert row["last_run_at"] == "2026-01-01T00:00:00Z"
        db.update_query_status(qid, status="success")
        row = db.get_query(qid)
        assert row["last_status"] == "success"
        assert row["last_error"] is None


def test_runs_lifecycle_and_listing():
    with Database(":memory:") as db:
        qid = db.ensure_query(site="ebay", query="bike")
        run_id = db.start_run(
            qid,
            site="ebay",
            query="bike",
            location="M5V",
            url="",
            started_at="2026-01-01T00:00:00Z",
        )
        running = db.list_runs()
        assert running[0]["status"] == "running"
        assert running[0]["finished_at"] is None
        db.finish_run(
            run_id,
            status="success",
            pages_visited=3,
            listings_found=10,
            listings_new=7,
            listings_updated=3,
            warnings=["careful"],
            finished_at="2026-01-01T00:01:00Z",
        )
        runs = db.list_runs()
        assert runs[0]["id"] == run_id
        assert runs[0]["status"] == "success"
        assert runs[0]["pages_visited"] == 3
        assert runs[0]["listings_found"] == 10
        assert runs[0]["listings_new"] == 7
        assert runs[0]["listings_updated"] == 3
        assert runs[0]["warnings"] == ["careful"]
        assert runs[0]["finished_at"] == "2026-01-01T00:01:00Z"
        assert db.stats()["last_run"]["id"] == run_id

        other = db.ensure_query(site="ebay", query="other")
        other_run = db.start_run(other, site="ebay", query="other")
        assert db.list_runs(limit=1)[0]["id"] == other_run
        assert [run["id"] for run in db.list_runs(query_id=qid)] == [run_id]


def test_record_listing_new_update_and_price_history():
    with Database(":memory:") as db:
        qid = db.ensure_query(site="ebay", query="bike")
        listing = make_listing()
        assert db.record_listing(qid, listing, now="2026-01-01T00:00:00Z") is True

        rows = db.list_listings()
        assert len(rows) == 1
        row = rows[0]
        assert row["site"] == "ebay"
        assert row["title"] == "Trek Road Bike"
        assert row["dedupe_key"] == "url:https://www.ebay.ca/itm/12345"
        assert row["extra"] == {"condition": "used"}
        assert row["domain"] == "www.ebay.ca"
        assert row["first_seen_at"] == "2026-01-01T00:00:00Z"
        assert row["last_seen_at"] == "2026-01-01T00:00:00Z"
        history = db.price_history(row["id"])
        assert len(history) == 1
        assert history[0]["price"] == 500.0

        # Same price: no new price history row, but timestamps/title refresh.
        updated = make_listing(title="Trek Road Bike (updated)", url="https://www.ebay.ca/itm/12345?hash=different")
        assert db.record_listing(qid, updated, now="2026-01-02T00:00:00Z") is False
        rows = db.list_listings()
        assert len(rows) == 1
        assert rows[0]["title"] == "Trek Road Bike (updated)"
        assert rows[0]["first_seen_at"] == "2026-01-01T00:00:00Z"
        assert rows[0]["last_seen_at"] == "2026-01-02T00:00:00Z"
        assert len(db.price_history(rows[0]["id"])) == 1

        # Price/currency change appends history.
        changed = make_listing(price=450.0, currency="USD", price_raw="US $450")
        assert db.record_listing(qid, changed, now="2026-01-03T00:00:00Z") is False
        history = db.price_history(rows[0]["id"])
        assert [(entry["price"], entry["currency"]) for entry in history] == [
            (500.0, "CAD"),
            (450.0, "USD"),
        ]


def test_record_listing_links_existing_listing_to_second_query():
    with Database(":memory:") as db:
        q1 = db.ensure_query(site="ebay", query="bike")
        q2 = db.ensure_query(site="ebay", query="bicycle")
        listing = make_listing()
        assert db.record_listing(q1, listing) is True
        assert db.record_listing(q2, listing) is False
        assert db.count_listings() == 1
        assert db.count_listings(query_id=q1) == 1
        assert db.count_listings(query_id=q2) == 1
        assert {row["id"] for row in db.list_queries()} == {q1, q2}
        for row in db.list_queries():
            assert row["listing_count"] == 1
        # Removing one query keeps the listing for the other query.
        db.remove_query(q1)
        assert db.count_listings(query_id=q2) == 1
        assert db.count_listings() == 1


def test_list_listings_filters_search_prices_and_pagination():
    with Database(":memory:") as db:
        qid = db.ensure_query(site="ebay", query="bike")
        cl_qid = db.ensure_query(site="craigslist", query="bike")
        l1 = make_listing(
            title="Trek 100% Road Bike",
            url="https://www.ebay.ca/itm/1",
            price=1000.0,
            location="Toronto, ON",
        )
        l2 = make_listing(
            title="Budget Bike",
            url="https://www.ebay.ca/itm/2",
            price=200.0,
            location="Ottawa, ON",
            currency="CAD",
            price_raw="C$200",
        )
        l3 = make_listing(
            site="craigslist",
            title="Under_score Bike",
            url="https://sfbay.craigslist.org/view/d/x/3",
            price=None,
            currency=None,
            price_raw=None,
            location="Berkeley, CA",
        )
        l4 = make_listing(
            title="No URL Bike",
            url=None,
            price=50.0,
            currency=None,
            price_raw="$50",
        )
        db.record_listing(qid, l1, now="2026-01-01T00:00:00Z")
        db.record_listing(qid, l2, now="2026-01-02T00:00:00Z")
        db.record_listing(cl_qid, l3, now="2026-01-03T00:00:00Z")
        db.record_listing(qid, l4, now="2026-01-04T00:00:00Z")

        assert db.count_listings() == 4
        assert db.count_listings(site="ebay") == 3
        assert [row["title"] for row in db.list_listings(query_id=cl_qid)] == [
            "Under_score Bike"
        ]
        # Literal % and _ are escaped in LIKE searches.
        pct = db.list_listings(search="100%")
        assert [row["title"] for row in pct] == ["Trek 100% Road Bike"]
        score = db.list_listings(search="Under_score")
        assert [row["title"] for row in score] == ["Under_score Bike"]
        assert db.list_listings(search="1000") == []  # raw price is C$1000, title has 100%
        assert [row["title"] for row in db.list_listings(search="C$200")] == ["Budget Bike"]
        assert [row["title"] for row in db.list_listings(search="Ottawa")] == ["Budget Bike"]

        assert [row["title"] for row in db.list_listings(min_price=100, max_price=1000)] == [
            "Budget Bike",
            "Trek 100% Road Bike",
        ]
        assert [row["title"] for row in db.list_listings(max_price=100)] == ["No URL Bike"]
        assert [row["title"] for row in db.list_listings(min_price=500)] == ["Trek 100% Road Bike"]
        assert db.count_listings(search="bike") == 4
        assert db.count_listings(min_price=100, max_price=1000) == 2
        assert db.count_listings(max_price=100) == 1
        assert db.count_listings(min_price=500) == 1
        assert db.count_listings(site="ebay", min_price=100, max_price=1000) == 2
        assert db.count_listings(site="craigslist", min_price=1) == 0
        assert db.count_listings(search="Ottawa", min_price=150, max_price=250) == 1

        # Ordered newest last_seen first; limit/offset applied.
        assert [row["title"] for row in db.list_listings()] == [
            "No URL Bike",
            "Under_score Bike",
            "Budget Bike",
            "Trek 100% Road Bike",
        ]
        page = db.list_listings(limit=2, offset=1)
        assert [row["title"] for row in page] == ["Under_score Bike", "Budget Bike"]

        no_url = [row for row in db.list_listings() if row["title"] == "No URL Bike"][0]
        assert no_url["url"] is None
        assert no_url["domain"] is None
        assert no_url["dedupe_key"].startswith("hash:")


def test_stats_and_transaction():
    with Database(":memory:") as db:
        qid = db.ensure_query(site="ebay", query="bike")
        db.record_listing(qid, make_listing())
        stats = db.stats()
        assert stats["queries"] == 1
        assert stats["active_queries"] == 1
        assert stats["listings"] == 1
        assert stats["runs"] == 0
        assert stats["last_run"] is None
        assert stats["database"] == ":memory:"

        with pytest.raises(RuntimeError):
            with db.transaction() as conn:
                conn.execute("DELETE FROM listings")
                raise RuntimeError("rollback")
        assert db.stats()["listings"] == 1


def test_database_context_manager_closes_connection(tmp_path):
    path = tmp_path / "ctx.db"
    with Database(path) as db:
        assert db.stats()["queries"] == 0
    with pytest.raises(Exception):
        db.conn.execute("SELECT 1")
