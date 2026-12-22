"""Tests for the read-only local dashboard and JSON API."""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from webscraper import dashboard as dashboard_module
from webscraper.dashboard import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DashboardHandler,
    _money,
    _safe_int,
    make_server,
    render_dashboard_html,
    serve_dashboard,
)
from webscraper.db import Database
from webscraper.models import Listing


def seed_dashboard_db(path: Path) -> tuple[int, int]:
    with Database(path) as db:
        qid = db.ensure_query(site="ebay", query="road bike", location="Toronto", max_items=10)
        cl_qid = db.ensure_query(site="craigslist", query="commuter", location="sfbay", max_items=10)
        db.set_query_active(cl_qid, False)
        db.record_listing(
            qid,
            Listing(
                site="ebay",
                title="Trek <b>Road</b> Bike",
                url="https://www.ebay.ca/itm/1?a=1&b=2",
                price=500.0,
                currency="CAD",
                price_raw="C$500",
                location="Toronto, ON",
                listing_id="1",
            ),
            now="2026-01-02T00:00:00Z",
        )
        db.record_listing(
            qid,
            Listing(
                site="ebay",
                title="Budget Commuter Bike",
                url="https://www.ebay.ca/itm/2",
                price=125.5,
                currency="CAD",
                price_raw="C$125.50",
                location="Ottawa, ON",
                listing_id="2",
            ),
            now="2026-01-01T00:00:00Z",
        )
        db.record_listing(
            cl_qid,
            Listing(
                site="craigslist",
                title="No Price Bike",
                url="https://sfbay.craigslist.org/view/d/x/3",
                price=None,
                currency=None,
                price_raw=None,
                location="Berkeley, CA",
            ),
            now="2026-01-03T00:00:00Z",
        )
        run_id = db.start_run(qid, site="ebay", query="road bike", started_at="2026-01-01T00:00:00Z")
        db.finish_run(
            run_id,
            status="error",
            pages_visited=2,
            listings_found=3,
            listings_new=2,
            listings_updated=1,
            warnings=["test warning"],
            error='<script>alert("x")</script>',
            finished_at="2026-01-01T00:01:00Z",
        )
        db.update_query_status(qid, status="success", run_at="2026-01-01T00:01:00Z")
        return qid, cl_qid


def test_money_and_safe_int_helpers():
    assert _money({"price": 500.0, "currency": "CAD"}) == "CAD 500"
    assert _money({"price": 125.5, "currency": "USD"}) == "USD 125.5"
    assert _money({"price": 12.25, "currency": None}) == "12.25"
    assert _money({"price": 10, "currency": "EUR"}) == "EUR 10"
    assert _money({"price": None, "currency": "CAD"}) == ""
    assert _safe_int("12") == 12
    assert _safe_int(7) == 7
    assert _safe_int("") is None
    assert _safe_int(None) is None
    assert _safe_int("abc") is None


def test_render_empty_dashboard(tmp_path: Path):
    html = render_dashboard_html(Database(tmp_path / "empty.db"))
    assert "<h1>Web Scraper Dashboard</h1>" in html
    assert 'http-equiv="refresh" content="5"' in html
    assert "auto-refresh every 5s" in html
    assert "No listings yet. Run a scrape or watch query." in html
    assert "No saved queries yet." in html
    assert "No runs yet." in html
    assert "All sites" in html
    assert "All queries" in html
    assert "0/0" in html


def test_render_populated_dashboard_filters_and_escaping(tmp_path: Path):
    db_path = tmp_path / "dash.db"
    qid, cl_qid = seed_dashboard_db(db_path)
    with Database(db_path) as db:
        html = render_dashboard_html(db, refresh_seconds=9)
        assert 'content="9"' in html
        assert "Trek &lt;b&gt;Road&lt;/b&gt; Bike" in html
        assert "<b>Road</b>" not in html
        assert "https://www.ebay.ca/itm/1?a=1&amp;b=2" in html
        assert "CAD 500" in html
        assert "CAD 125.5" in html
        assert "No Price Bike" in html
        assert "Last run: #1 ebay (error, 2026-01-01T00:01:00Z)" in html
        assert "#1 ebay: road bike" in html
        assert "#2 craigslist: commuter" in html
        assert 'value="ebay"' in html
        assert 'value="craigslist"' in html
        assert "1/2" in html  # active/total queries
        assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in html
        assert "<script>" not in html

        filtered = render_dashboard_html(db, search="Budget")
        assert "Budget Commuter Bike" in filtered
        assert "Trek &lt;b&gt;Road&lt;/b&gt; Bike" not in filtered
        assert "1 shown / 1 matched" in filtered
        assert 'value="Budget"' in filtered

        by_site = render_dashboard_html(db, site="craigslist")
        assert "No Price Bike" in by_site
        assert "Budget Commuter Bike" not in by_site
        assert '<option value="craigslist" selected>' in by_site

        by_query = render_dashboard_html(db, query_id=qid)
        assert "Budget Commuter Bike" in by_query
        assert "No Price Bike" not in by_query
        assert f'<option value="{qid}" selected>' in by_query
        inactive_by_query = render_dashboard_html(db, query_id=cl_qid)
        assert "No Price Bike" in inactive_by_query
        assert "Budget Commuter Bike" not in inactive_by_query

        limited = render_dashboard_html(db, limit=1)
        assert "1 shown / 3 matched" in limited
        assert "No Price Bike" in limited
        assert "Budget Commuter Bike" not in limited


def test_dashboard_http_server(tmp_path: Path):
    db_path = tmp_path / "dash.db"
    qid, cl_qid = seed_dashboard_db(db_path)
    logger = logging.getLogger("test.dashboard")
    server = make_server(db_path, host="127.0.0.1", port=0, logger=logger)
    assert isinstance(server, dashboard_module.ThreadingHTTPServer)
    assert server.RequestHandlerClass.db_path == db_path.resolve()
    assert server.RequestHandlerClass.logger is logger
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(base + "/") as response:
            body = response.read().decode("utf-8")
            assert response.status == 200
            assert response.headers["Content-Type"] == "text/html; charset=utf-8"
            assert response.headers["Cache-Control"] == "no-store"
            assert "Web Scraper Dashboard" in body
            assert "Trek &lt;b&gt;Road&lt;/b&gt; Bike" in body

        with opener.open(base + "/index.html?site=ebay&search=budget") as response:
            body = response.read().decode("utf-8")
            assert "Budget Commuter Bike" in body
            assert "No Price Bike" not in body

        url = f"{base}/api/listings?site=ebay&query_id={qid}&search=road&limit=1"
        with opener.open(url) as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == "application/json; charset=utf-8"
            payload = json.loads(response.read().decode("utf-8"))
        assert set(payload) == {"stats", "queries", "listings"}
        assert payload["stats"]["listings"] == 3
        assert payload["stats"]["runs"] == 1
        assert len(payload["queries"]) == 2
        assert [row["title"] for row in payload["listings"]] == ["Trek <b>Road</b> Bike"]
        assert payload["listings"][0]["extra"] == {}

        with opener.open(base + "/api/listings") as response:
            everything = json.loads(response.read().decode("utf-8"))
        assert len(everything["listings"]) == 3

        with opener.open(base + "/api/listings?limit=-5&query_id=abc") as response:
            clamped = json.loads(response.read().decode("utf-8"))
        assert len(clamped["listings"]) == 1

        with opener.open(base + "/api/listings?limit=99999") as response:
            high_limit = json.loads(response.read().decode("utf-8"))
        assert len(high_limit["listings"]) == 3

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            opener.open(base + "/does-not-exist")
        assert excinfo.value.code == 404
        assert excinfo.value.read() == b"Not found"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_serve_dashboard_closes_server(monkeypatch, tmp_path: Path, caplog):
    closed = []

    class FakeServer:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            closed.append(True)

    def fake_make_server(db_path, *, host, port, logger):
        assert db_path == tmp_path / "x.db"
        assert host == "127.0.0.1"
        assert port == 9999
        return FakeServer()

    monkeypatch.setattr(dashboard_module, "make_server", fake_make_server)
    logger = logging.getLogger("test.serve")
    caplog.set_level(logging.INFO, logger="test.serve")
    with pytest.raises(KeyboardInterrupt):
        serve_dashboard(tmp_path / "x.db", port=9999, logger=logger)
    assert closed == [True]
    assert "Dashboard listening on http://127.0.0.1:9999/" in caplog.text


def test_dashboard_constants_and_defaults():
    assert DEFAULT_HOST == "127.0.0.1"
    assert DEFAULT_PORT == 8765
    assert DashboardHandler.server_version == "WebScraperDashboard/2.0"
