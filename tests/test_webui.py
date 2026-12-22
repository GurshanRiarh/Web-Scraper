"""Tests for the interactive local web UI, JSON API and security boundaries."""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import shutil
import socket
import stat
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from webscraper import __version__, cli, dashboard as dashboard_module, webui
from webscraper.cookies import save_session_file
from webscraper.db import DB_EXPORT_FIELDS, Database
from webscraper.exceptions import AccessBlockedError
from webscraper.models import Listing, ScrapeResult, utc_now_iso


def seed_db(path: Path) -> tuple[int, int]:
    with Database(path) as db:
        qid = db.ensure_query(site="ebay", query="road bike", location="Toronto", max_items=10)
        cl_qid = db.ensure_query(
            site="craigslist", query="commuter", location="sfbay", max_items=10
        )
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
                extra={"condition": "used"},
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
        error_run = db.start_run(
            qid, site="ebay", query="road bike", started_at="2026-01-01T00:00:00Z"
        )
        db.finish_run(
            error_run,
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
        ok_run = db.start_run(
            cl_qid, site="craigslist", query="commuter", started_at="2026-01-03T00:00:00Z"
        )
        db.finish_run(
            ok_run,
            status="success",
            pages_visited=1,
            listings_found=1,
            listings_new=1,
            listings_updated=0,
            warnings=["slow page"],
            finished_at="2026-01-03T00:01:00Z",
        )
        db.update_query_status(cl_qid, status="success", run_at="2026-01-03T00:01:00Z")
        return qid, cl_qid


class FakeAdapter:
    def __init__(self, site: str, *, session_dir=None, fail: bool = False, **kwargs):
        self.site = site
        self.session_dir = Path(session_dir) if session_dir is not None else None
        self.fail = fail
        self.resolve_calls = []
        self.requests = []

    def resolve_start_url(self, request):
        self.resolve_calls.append(request)
        return f"https://example.test/{request.site}/search"

    def state_file_path(self) -> Path:
        base = self.session_dir or Path("sessions")
        return base / f"{self.site}.json"

    def scrape(self, request, *, on_listing=None):
        self.requests.append(request)
        if self.fail:
            raise AccessBlockedError("blocked by test")
        label = request.query or "item"
        listings = [
            Listing(
                site=self.site,
                title=f"{label} one",
                url=f"https://example.test/{self.site}/one",
                price=100.0,
                currency="CAD",
                price_raw="C$100",
                location=request.location or "Test",
                listing_id=f"{self.site}-1",
            ),
            Listing(
                site=self.site,
                title=f"{label} two",
                url=f"https://example.test/{self.site}/two",
                price=250.0,
                currency="CAD",
                price_raw="C$250",
                location=request.location or "Test",
                listing_id=f"{self.site}-2",
            ),
        ]
        for listing in listings:
            if on_listing is not None:
                on_listing(listing)
        now = utc_now_iso()
        return ScrapeResult(
            site=self.site,
            request=request,
            listings=listings,
            start_url=f"https://example.test/{self.site}/search",
            final_url=f"https://example.test/{self.site}/search",
            pages_visited=1,
            warnings=[],
            started_at=now,
            finished_at=now,
            duration_seconds=0.5,
        )


def install_fake_scraper(monkeypatch, *, fail_sites=()):
    created = []

    def fake_create(site, **kwargs):
        adapter = FakeAdapter(
            site,
            session_dir=kwargs.get("session_dir"),
            fail=site in fail_sites,
        )
        created.append(adapter)
        return adapter

    monkeypatch.setattr(cli, "create_scraper", fake_create)
    return created


@pytest.fixture
def ui_ctx(tmp_path):
    db_path = tmp_path / "ui.db"
    qid, cl_qid = seed_db(db_path)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    logger = logging.getLogger("test.webui")
    server = webui.make_server(
        db_path,
        host="127.0.0.1",
        port=0,
        session_dir=sessions,
        logger=logger,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield SimpleNamespace(
            base=base,
            server=server,
            opener=opener,
            db_path=db_path,
            sessions=sessions,
            qid=qid,
            cl_qid=cl_qid,
            logger=logger,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def http_request(opener, url, *, method="GET", headers=None, data=None):
    request = urllib.request.Request(
        url, data=data, headers=headers or {}, method=method
    )
    try:
        with opener.open(request) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def request_json(opener, url, *, method="GET", body=None, headers=None, ui_header=True):
    merged = {}
    if ui_header and method != "GET":
        merged[webui.UI_REQUEST_HEADER] = webui.UI_REQUEST_VALUE
    data = None
    if body is not None:
        merged["Content-Type"] = "application/json"
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    merged.update(headers or {})
    status, response_headers, raw = http_request(
        opener, url, method=method, headers=merged, data=data
    )
    content_type = response_headers.get("Content-Type", "")
    payload = json.loads(raw.decode("utf-8")) if "application/json" in content_type else raw
    return status, response_headers, payload


def test_render_ui_html_assets_and_constants():
    html = webui.render_ui_html()
    assert "{{VERSION}}" not in html
    assert __version__ in html
    assert '<link rel="stylesheet" href="/app.css">' in html
    assert '<script src="/app.js" defer></script>' in html
    for tab in ("overview", "scrape", "listings", "queries", "runs", "sessions"):
        assert f'data-tab="{tab}"' in html
    assert "style=" not in html
    assert "style=" not in webui.APP_JS
    assert ".grid-full" in webui.APP_CSS
    for endpoint in (
        "/api/overview",
        "/api/listings",
        "/api/listings/export",
        "/api/runs",
        "/api/queries",
        "/api/sites",
        "/api/sessions",
        "/api/scrape",
        "/api/queries/run-active",
        "/api/cookies/import",
        "/api/cookies/clear",
    ):
        assert endpoint in webui.APP_JS
    assert "style-src 'self'" in webui.SECURITY_HEADERS["Content-Security-Policy"]
    assert "unsafe-inline" not in webui.SECURITY_HEADERS["Content-Security-Policy"]
    assert webui.DEFAULT_HOST == "127.0.0.1"
    assert webui.DEFAULT_PORT == 8765
    assert webui.REFRESH_SECONDS == 5
    assert webui.UIHandler.server_version == f"WebScraperUI/{__version__}"


def test_ui_get_assets_and_core_endpoints(ui_ctx):
    status, headers, raw = http_request(
        ui_ctx.opener, ui_ctx.base + "/", headers={"Accept": "text/html"}
    )
    assert status == 200
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["Permissions-Policy"] == "camera=(), microphone=(), geolocation=()"
    body = raw.decode("utf-8")
    assert "Web Scraper" in body
    assert __version__ in body
    assert "Trek" not in body

    for path, content_type, expected in (
        ("/index.html", "text/html; charset=utf-8", webui.render_ui_html().encode("utf-8")),
        ("/app.css", "text/css; charset=utf-8", webui.APP_CSS.encode("utf-8")),
        ("/app.js", "text/javascript; charset=utf-8", webui.APP_JS.encode("utf-8")),
    ):
        status, headers, raw = http_request(ui_ctx.opener, ui_ctx.base + path)
        assert status == 200
        assert headers["Content-Type"] == content_type
        assert raw == expected

    status, headers, raw = http_request(ui_ctx.opener, ui_ctx.base + "/favicon.ico")
    assert status == 204
    assert raw == b""

    status, headers, payload = request_json(ui_ctx.opener, ui_ctx.base + "/api/overview")
    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert payload["stats"]["listings"] == 3
    assert payload["stats"]["queries"] == 2
    assert payload["stats"]["active_queries"] == 1
    assert payload["stats"]["runs"] == 2
    assert payload["stats"]["database"] == str(ui_ctx.db_path)
    assert payload["last_run"]["id"] == payload["stats"]["last_run"]["id"]
    assert [query["id"] for query in payload["active_queries"]] == [ui_ctx.qid]
    assert len(payload["recent_runs"]) == 2
    assert payload["recent_runs"][0]["warnings"] == ["slow page"]
    assert len(payload["recent_listings"]) == 3
    assert {site["site"] for site in payload["sites"]} == {
        "facebook_marketplace",
        "ebay",
        "craigslist",
    }

    status, headers, payload = request_json(ui_ctx.opener, ui_ctx.base + "/api/queries")
    assert status == 200
    assert len(payload["queries"]) == 2
    assert {query["site"] for query in payload["queries"]} == {"ebay", "craigslist"}

    status, headers, payload = request_json(ui_ctx.opener, ui_ctx.base + "/api/sites")
    assert status == 200
    assert len(payload["sites"]) == 3
    assert payload["sites"][0]["display_name"]

    status, headers, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/runs?limit=99999"
    )
    assert status == 200
    assert payload["limit"] == webui.MAX_RUNS_LIMIT
    assert len(payload["runs"]) == 2
    status, headers, payload = request_json(
        ui_ctx.opener, ui_ctx.base + f"/api/runs?query_id={ui_ctx.qid}"
    )
    assert status == 200
    assert [run["query_id"] for run in payload["runs"]] == [ui_ctx.qid]
    assert payload["runs"][0]["warnings"] == ["test warning"]

    status, headers, raw = http_request(ui_ctx.opener, ui_ctx.base + "/does-not-exist")
    assert status == 404
    assert headers["Content-Type"] == "text/plain; charset=utf-8"
    assert raw == b"Not found"

    status, headers, payload = request_json(ui_ctx.opener, ui_ctx.base + "/api/nope")
    assert status == 404
    assert payload == {"error": "Not found."}


def test_ui_listing_filters_pagination_and_errors(ui_ctx):
    status, headers, payload = request_json(ui_ctx.opener, ui_ctx.base + "/api/listings")
    assert status == 200
    assert set(payload) == {
        "stats",
        "queries",
        "listings",
        "total",
        "limit",
        "offset",
        "filters",
    }
    assert payload["total"] == 3
    assert payload["limit"] == webui.DEFAULT_LISTINGS_LIMIT
    assert payload["offset"] == 0
    assert payload["filters"] == {
        "site": None,
        "query_id": None,
        "search": None,
        "min_price": None,
        "max_price": None,
    }
    assert [row["title"] for row in payload["listings"]] == [
        "No Price Bike",
        "Trek <b>Road</b> Bike",
        "Budget Commuter Bike",
    ]
    assert payload["listings"][1]["extra"] == {"condition": "used"}

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?site=ebay&search=Budget"
    )
    assert status == 200
    assert payload["total"] == 1
    assert [row["title"] for row in payload["listings"]] == ["Budget Commuter Bike"]

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?min_price=200"
    )
    assert status == 200
    assert payload["total"] == 1
    assert payload["listings"][0]["price"] == 500.0

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?max_price=200"
    )
    assert status == 200
    assert payload["total"] == 1
    assert payload["listings"][0]["price"] == 125.5

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + f"/api/listings?query_id={ui_ctx.cl_qid}"
    )
    assert status == 200
    assert payload["total"] == 1
    assert payload["listings"][0]["title"] == "No Price Bike"

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?min_price=100&max_price=300&limit=1"
    )
    assert status == 200
    assert payload["total"] == 1
    assert payload["listings"][0]["price"] == 125.5

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?limit=1&offset=1"
    )
    assert status == 200
    assert payload["limit"] == 1
    assert payload["offset"] == 1
    assert payload["total"] == 3
    assert [row["title"] for row in payload["listings"]] == ["Trek <b>Road</b> Bike"]

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?limit=-5&query_id=abc&offset=-3"
    )
    assert status == 200
    assert payload["limit"] == 1
    assert payload["offset"] == 0
    assert payload["total"] == 3
    assert len(payload["listings"]) == 1

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?limit=99999"
    )
    assert status == 200
    assert payload["limit"] == webui.MAX_LISTINGS_LIMIT

    for query in (
        "min_price=500&max_price=100",
        "min_price=nan",
        "max_price=Infinity",
        "min_price=abc",
    ):
        status, _, payload = request_json(
            ui_ctx.opener, ui_ctx.base + f"/api/listings?{query}"
        )
        assert status == 400, query
        assert "error" in payload
    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings?site=unknown"
    )
    assert status == 400
    assert "Unknown site" in payload["error"]


def test_ui_export_endpoints(ui_ctx):
    status, headers, raw = http_request(
        ui_ctx.opener, ui_ctx.base + "/api/listings/export?format=csv&site=ebay"
    )
    assert status == 200
    assert headers["Content-Type"] == "text/csv; charset=utf-8"
    assert re.search(
        r'filename="webscraper-listings-\d{8}-\d{6}\.csv"',
        headers["Content-Disposition"],
    )
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))
    assert list(rows[0]) == list(DB_EXPORT_FIELDS)
    assert [row["title"] for row in rows] == [
        "Trek <b>Road</b> Bike",
        "Budget Commuter Bike",
    ]
    assert rows[0]["price"] == "500.0"
    assert json.loads(rows[0]["extra"]) == {"condition": "used"}
    assert rows[1]["extra"] == "{}"

    status, headers, raw = http_request(
        ui_ctx.opener,
        ui_ctx.base + "/api/listings/export?format=json&min_price=200",
    )
    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    payload = json.loads(raw.decode("utf-8"))
    assert len(payload) == 1
    assert payload[0]["title"] == "Trek <b>Road</b> Bike"
    assert payload[0]["extra"] == {"condition": "used"}

    status, headers, raw = http_request(
        ui_ctx.opener, ui_ctx.base + "/api/listings/export?format=jsonl"
    )
    assert status == 200
    assert headers["Content-Type"] == "application/x-ndjson; charset=utf-8"
    lines = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    assert len(lines) == 3
    assert [line["title"] for line in lines][0] == "No Price Bike"

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings/export?format=xml"
    )
    assert status == 400
    assert "Export format must be one of" in payload["error"]
    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/listings/export?min_price=5&max_price=1"
    )
    assert status == 400
    assert "Minimum price" in payload["error"]


def test_ui_sessions_hide_cookie_values(ui_ctx):
    session_path = ui_ctx.sessions / "facebook_marketplace.json"
    save_session_file(
        session_path,
        [
            {
                "name": "c_user",
                "value": "super-secret-cookie-value",
                "domain": ".facebook.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expires": 4102444800,
                "sameSite": "Lax",
            }
        ],
    )

    status, headers, raw = http_request(
        ui_ctx.opener, ui_ctx.base + "/api/sessions"
    )
    assert status == 200
    assert "super-secret-cookie-value" not in raw.decode("utf-8")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["session_dir"] == str(ui_ctx.sessions)
    sessions = {entry["site"]: entry for entry in payload["sessions"]}
    assert set(sessions) == {"facebook_marketplace", "ebay", "craigslist"}
    facebook = sessions["facebook_marketplace"]
    assert facebook["exists"] is True
    assert facebook["session_file"] == str(session_path)
    assert facebook["saved_at"]
    assert facebook["updated_at"]
    assert facebook["error"] is None
    assert [cookie["name"] for cookie in facebook["cookies"]] == ["c_user"]
    assert facebook["cookies"][0]["domain"] == ".facebook.com"
    assert facebook["cookies"][0]["secure"] is True
    assert facebook["cookies"][0]["httpOnly"] is True
    assert "value" not in facebook["cookies"][0]
    assert sessions["ebay"]["exists"] is False


def test_ui_cookie_import_and_clear(ui_ctx):
    status, headers, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/cookies/import",
        method="POST",
        body={
            "site": "facebook",
            "text": "Cookie: c_user=123; xs=super-secret-cookie-value",
        },
    )
    assert status == 200
    assert payload["site"] == "facebook_marketplace"
    assert payload["format"] == "header"
    assert payload["cookies"] == 2
    assert payload["domains"] == [".facebook.com"]
    target = ui_ctx.sessions / "facebook_marketplace.json"
    assert payload["session_file"] == str(target)
    assert target.is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert "super-secret-cookie-value" in target.read_text(encoding="utf-8")
    assert "super-secret-cookie-value" not in json.dumps(payload)

    status, _, payload = request_json(
        ui_ctx.opener, ui_ctx.base + "/api/sessions"
    )
    assert status == 200
    raw_sessions = json.dumps(payload)
    assert "super-secret-cookie-value" not in raw_sessions
    facebook = next(
        entry for entry in payload["sessions"] if entry["site"] == "facebook_marketplace"
    )
    assert facebook["exists"] is True
    assert {cookie["name"] for cookie in facebook["cookies"]} == {"c_user", "xs"}

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/cookies/clear",
        method="POST",
        body={"site": "facebook"},
    )
    assert status == 200
    assert payload["removed"] is True
    assert not target.exists()

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/cookies/clear",
        method="POST",
        body={"site": "facebook"},
    )
    assert status == 200
    assert payload["removed"] is False

    for body in (
        {"site": "facebook", "text": ""},
        {"site": "facebook"},
        {"text": "Cookie: a=b"},
        {"site": "unknown", "text": "Cookie: a=b"},
    ):
        status, _, payload = request_json(
            ui_ctx.opener,
            ui_ctx.base + "/api/cookies/import",
            method="POST",
            body=body,
        )
        assert status == 400, body
        assert "error" in payload


def test_ui_mutation_security_and_body_validation(ui_ctx):
    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries",
        method="POST",
        body={"site": "ebay", "query": "bike"},
        ui_header=False,
    )
    assert status == 403
    assert "X-Requested-With" in payload["error"]

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries",
        method="POST",
        body={"site": "ebay", "query": "bike"},
        headers={"Content-Type": "text/plain"},
    )
    assert status == 415
    assert "application/json" in payload["error"]

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries",
        method="POST",
        body=b"{not json",
    )
    assert status == 400
    assert "valid JSON" in payload["error"]

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries",
        method="POST",
        body=b"[]",
    )
    assert status == 400
    assert "JSON object" in payload["error"]

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + f"/api/queries/{ui_ctx.qid}",
        method="DELETE",
        ui_header=False,
    )
    assert status == 403
    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries/999999",
        method="DELETE",
    )
    assert status == 404
    assert "not found" in payload["error"]
    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries/not-a-number",
        method="DELETE",
    )
    assert status == 404

    host, port = ui_ctx.server.server_address[:2]
    oversized = (
        "POST /api/queries HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"{webui.UI_REQUEST_HEADER}: {webui.UI_REQUEST_VALUE}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {webui.MAX_BODY_BYTES + 1}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(oversized)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    response = b"".join(chunks)
    assert b" 413 " in response.split(b"\r\n", 1)[0]
    assert b"too large" in response

    missing_length = (
        "POST /api/queries HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"{webui.UI_REQUEST_HEADER}: {webui.UI_REQUEST_VALUE}\r\n"
        "Content-Type: application/json\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(missing_length)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    response = b"".join(chunks)
    assert b" 411 " in response.split(b"\r\n", 1)[0]


def test_ui_query_crud_scrape_and_run(monkeypatch, ui_ctx):
    created = install_fake_scraper(monkeypatch)

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries",
        method="POST",
        body={
            "site": "facebook",
            "query": "road bike",
            "location": "toronto",
            "max_items": "12",
            "max_pages": 2,
        },
    )
    assert status == 200
    row = payload["query"]
    query_id = row["id"]
    assert row["site"] == "facebook_marketplace"
    assert row["query"] == "road bike"
    assert row["max_items"] == 12
    assert row["max_pages"] == 2
    assert row["active"] == 1
    assert created[-1].resolve_calls

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries",
        method="POST",
        body={
            "site": "facebook",
            "query": "road bike",
            "location": "toronto",
            "max_items": 7,
        },
    )
    assert status == 200
    assert payload["query"]["id"] == query_id
    assert payload["query"]["max_items"] == 7
    with Database(ui_ctx.db_path) as db:
        assert db.stats()["queries"] == 3

    for body in (
        {"site": "facebook"},
        {"site": "unknown", "query": "bike"},
        {"site": "ebay", "query": "bike", "max_items": 0},
        {"site": "ebay", "query": "bike", "max_pages": 0},
        {"site": "ebay", "query": "bike", "max_items": 1.5},
    ):
        status, _, payload = request_json(
            ui_ctx.opener,
            ui_ctx.base + "/api/queries",
            method="POST",
            body=body,
        )
        assert status == 400, body
        assert "error" in payload

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/scrape",
        method="POST",
        body={"site": "ebay", "query": "road bike", "max_items": 2},
    )
    assert status == 200
    summary = payload["summary"]
    assert summary["status"] == "success"
    assert summary["site"] == "ebay"
    assert summary["listings"] == 2
    assert summary["new_listings"] == 2
    assert summary["updated_listings"] == 0
    assert summary["pages_visited"] == 1
    assert summary["duration_seconds"] == 0.5
    assert summary["database"] == str(ui_ctx.db_path)
    scrape_query_id = summary["query_id"]
    with Database(ui_ctx.db_path) as db:
        assert db.stats()["listings"] == 5
        assert db.stats()["runs"] == 3
        assert db.get_query(scrape_query_id)["query"] == "road bike"

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/scrape",
        method="POST",
        body={"site": "ebay", "query": "road bike", "max_items": 2},
    )
    assert status == 200
    summary = payload["summary"]
    assert summary["new_listings"] == 0
    assert summary["updated_listings"] == 2
    assert summary["query_id"] == scrape_query_id
    with Database(ui_ctx.db_path) as db:
        assert db.stats()["listings"] == 5
        assert db.stats()["runs"] == 4

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + f"/api/queries/{scrape_query_id}/run",
        method="POST",
        body={},
    )
    assert status == 200
    assert payload["summary"]["query_id"] == scrape_query_id
    assert payload["summary"]["new_listings"] == 0
    assert payload["summary"]["updated_listings"] == 2

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + f"/api/queries/{ui_ctx.cl_qid}/enable",
        method="POST",
        body={},
    )
    assert status == 200
    assert payload == {"query_id": ui_ctx.cl_qid, "active": True}
    with Database(ui_ctx.db_path) as db:
        assert db.get_query(ui_ctx.cl_qid)["active"] == 1

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + f"/api/queries/{ui_ctx.cl_qid}/disable",
        method="POST",
        body={},
    )
    assert status == 200
    assert payload == {"query_id": ui_ctx.cl_qid, "active": False}
    with Database(ui_ctx.db_path) as db:
        assert db.get_query(ui_ctx.cl_qid)["active"] == 0

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries/999999/run",
        method="POST",
        body={},
    )
    assert status == 404
    assert "not found" in payload["error"]
    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries/999999/enable",
        method="POST",
        body={},
    )
    assert status == 404

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + f"/api/queries/{query_id}",
        method="DELETE",
    )
    assert status == 200
    assert payload == {"removed": query_id}
    with Database(ui_ctx.db_path) as db:
        assert db.get_query(query_id) is None
        assert db.stats()["listings"] == 5


def test_ui_run_active_reports_success_and_errors(monkeypatch, ui_ctx):
    with Database(ui_ctx.db_path) as db:
        db.set_query_active(ui_ctx.cl_qid, True)
    created = install_fake_scraper(monkeypatch, fail_sites={"craigslist"})

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/queries/run-active",
        method="POST",
        body={},
    )
    assert status == 200
    summaries = payload["summaries"]
    assert [summary["site"] for summary in summaries] == ["ebay", "craigslist"]
    assert summaries[0]["status"] == "success"
    assert summaries[0]["new_listings"] == 2
    assert summaries[1]["status"] == "error"
    assert summaries[1]["error"] == "blocked by test"
    assert len(created) == 2
    with Database(ui_ctx.db_path) as db:
        assert db.stats()["listings"] == 5
        assert db.stats()["runs"] == 4
        assert db.get_query(ui_ctx.cl_qid)["last_status"] == "error"
        assert "blocked by test" in db.get_query(ui_ctx.cl_qid)["last_error"]
        assert db.list_runs(limit=1)[0]["status"] == "error"


def test_ui_scrape_failure_returns_api_error_and_records_run(monkeypatch, ui_ctx):
    install_fake_scraper(monkeypatch, fail_sites={"ebay"})

    status, _, payload = request_json(
        ui_ctx.opener,
        ui_ctx.base + "/api/scrape",
        method="POST",
        body={"site": "ebay", "query": "blocked bike"},
    )
    assert status == 400
    assert payload["error"] == "blocked by test"
    with Database(ui_ctx.db_path) as db:
        assert db.stats()["runs"] == 3
        newest = db.list_runs(limit=1)[0]
        assert newest["status"] == "error"
        assert newest["error"] == "blocked by test"
        query = next(row for row in db.list_queries() if row["query"] == "blocked bike")
        assert query["last_status"] == "error"


def test_make_server_binds_handler_and_ui_defaults(ui_ctx):
    assert isinstance(ui_ctx.server, webui.ThreadingHTTPServer)
    handler = ui_ctx.server.RequestHandlerClass
    assert handler.db_path == ui_ctx.db_path
    assert handler.session_dir == ui_ctx.sessions
    assert handler.logger is ui_ctx.logger
    assert handler.server_version == f"WebScraperUI/{__version__}"


def test_serve_ui_closes_server(monkeypatch, tmp_path, caplog):
    seen = {}
    closed = []

    class FakeServer:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            closed.append(True)

    def fake_make_server(db_path, *, host, port, session_dir, logger):
        seen.update(
            db_path=db_path,
            host=host,
            port=port,
            session_dir=session_dir,
            logger=logger,
        )
        return FakeServer()

    monkeypatch.setattr(webui, "make_server", fake_make_server)
    logger = logging.getLogger("test.serve")
    caplog.set_level(logging.INFO, logger="test.serve")
    with pytest.raises(KeyboardInterrupt):
        webui.serve_ui(tmp_path / "x.db", port=9999, logger=logger)
    assert seen == {
        "db_path": tmp_path / "x.db",
        "host": "127.0.0.1",
        "port": 9999,
        "session_dir": None,
        "logger": logger,
    }
    assert closed == [True]
    assert "Web UI listening on http://127.0.0.1:9999/" in caplog.text


def test_dashboard_module_is_compatibility_shim(monkeypatch, tmp_path, caplog):
    assert dashboard_module.DashboardHandler is webui.UIHandler
    assert dashboard_module.DEFAULT_HOST == webui.DEFAULT_HOST
    assert dashboard_module.DEFAULT_PORT == webui.DEFAULT_PORT
    assert dashboard_module.render_dashboard_html() == webui.render_ui_html()

    closed = []

    class FakeServer:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            closed.append(True)

    def fake_make_server(db_path, *, host, port, session_dir, logger):
        assert db_path == tmp_path / "legacy.db"
        assert host == "127.0.0.1"
        assert port == 9999
        assert session_dir is None
        return FakeServer()

    monkeypatch.setattr(dashboard_module, "make_server", fake_make_server)
    logger = logging.getLogger("test.dashboard")
    caplog.set_level(logging.INFO, logger="test.dashboard")
    with pytest.raises(KeyboardInterrupt):
        dashboard_module.serve_dashboard(
            tmp_path / "legacy.db", port=9999, logger=logger
        )
    assert closed == [True]
    assert "Dashboard listening on http://127.0.0.1:9999/" in caplog.text


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_app_js_syntax_with_node(tmp_path):
    path = tmp_path / "app.js"
    path.write_text(webui.APP_JS, encoding="utf-8")
    result = subprocess.run(
        ["node", "--check", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
