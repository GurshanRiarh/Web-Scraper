"""CLI tests (DB-backed, HTTP fakes, no browser or network)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from fakes import FakeFetcher
from webscraper import __version__, cli
from webscraper.config import CONFIG_DIR, load_builtin_config
from webscraper.db import Database
from webscraper.models import Listing
from webscraper.selector import make_soup
from webscraper.sites.registry import create_scraper as real_create_scraper


def cards_for(config, html):
    soup = make_soup(html)
    cards: list[str] = []
    seen: set[str] = set()
    for selector in config.card.selectors:
        for node in soup.select(selector):
            card = str(node)
            if card not in seen:
                seen.add(card)
                cards.append(card)
    return cards


def make_ebay_responder(cards, first=(0, 1, 2), later=(2, 3)):
    def respond(url: str, referer, warmup) -> str:
        pgn = int(parse_qs(urlsplit(url).query).get("_pgn", ["1"])[0])
        selected = [cards[index] for index in (first if pgn == 1 else later)]
        return "<html><body><ul class='srp-results'>" + "".join(selected) + "</ul></body></html>"

    return respond


def patch_create(monkeypatch, *, responder=None, pages=None, default=None):
    def fake_create(site, **kwargs):
        if responder is not None:
            fetcher = FakeFetcher(responder=responder)
        else:
            fetcher = FakeFetcher(pages=pages, default=default)
        kwargs.setdefault("sleeper", lambda seconds: None)
        return real_create_scraper(site, fetcher=fetcher, **kwargs)

    monkeypatch.setattr(cli, "create_scraper", fake_create)


def ebay_cards(fixture_html):
    config = load_builtin_config("ebay")
    return cards_for(config, fixture_html("ebay.html"))


# ---------------------------------------------------------------------------
# sites / dry-run / parse / validate / version
# ---------------------------------------------------------------------------


def test_sites_command_text(capsys):
    rc = cli.main(["sites"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "facebook_marketplace (Facebook Marketplace)" in out
    assert "aliases: facebook, fb" in out
    assert "login: no" in out
    assert "http: chrome" in out
    assert "pagination: none" in out
    assert "ebay (eBay)" in out
    assert "http: firefox" in out
    assert "craigslist (Craigslist)" in out


def test_sites_command_json(capsys):
    rc = cli.main(["sites", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert {entry["site"] for entry in payload} == {
        "craigslist",
        "ebay",
        "facebook_marketplace",
    }
    assert all(entry["error"] is None for entry in payload)
    by_site = {entry["site"]: entry for entry in payload}
    assert by_site["ebay"]["impersonate"] == "firefox"
    assert by_site["facebook_marketplace"]["requires_login"] is False


def test_dry_run_ebay(capsys, tmp_path):
    db_path = tmp_path / "dry.db"
    rc = cli.main(
        [
            "scrape",
            "ebay",
            "-q",
            "road bike",
            "-l",
            "M5V",
            "--dry-run",
            "--db",
            str(db_path),
            "--proxy",
            "http://proxy:8080",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["site"] == "ebay"
    assert payload["start_url"] == (
        "https://www.ebay.ca/sch/i.html?_nkw=road+bike&_ipg=60&_stpos=M5V"
    )
    assert payload["pagination_strategy"] == "url"
    assert payload["requires_login"] is False
    assert payload["session_file"].endswith("ebay.json")
    assert payload["impersonate"] == "firefox"
    assert payload["max_items"] == 50
    assert payload["max_pages"] == 5
    assert payload["database"] == str(db_path)
    assert payload["dry_run"] is True
    assert not db_path.exists()


def test_dry_run_facebook_alias(capsys, tmp_path):
    rc = cli.main(
        [
            "scrape",
            "fb",
            "--query",
            "bike",
            "--location",
            "toronto",
            "--dry-run",
            "--db",
            str(tmp_path / "dry.db"),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["site"] == "facebook_marketplace"
    assert payload["start_url"] == (
        "https://www.facebook.com/marketplace/toronto/search?query=bike"
    )
    assert payload["pagination_strategy"] == "none"
    assert payload["requires_login"] is False
    assert payload["session_file"].endswith("facebook_marketplace.json")
    assert payload["max_pages"] == 1


def test_dry_run_craigslist_short_flags(capsys, tmp_path):
    rc = cli.main(
        [
            "scrape",
            "cl",
            "-q",
            "bike",
            "-l",
            "sfbay",
            "--dry-run",
            "--db",
            str(tmp_path / "dry.db"),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["site"] == "craigslist"
    assert payload["start_url"] == "https://sfbay.craigslist.org/search/sss?query=bike"
    assert payload["pagination_strategy"] == "url"


def test_dry_run_with_session_dir_and_limits(capsys, tmp_path):
    rc = cli.main(
        [
            "scrape",
            "facebook",
            "--query",
            "bike",
            "--location",
            "toronto",
            "--max-items",
            "5",
            "--max-pages",
            "2",
            "--session-dir",
            str(tmp_path),
            "--no-save-session",
            "--impersonate",
            "safari",
            "--dry-run",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["max_items"] == 5
    assert payload["max_pages"] == 2
    assert payload["impersonate"] == "safari"
    assert Path(payload["session_file"]) == tmp_path / "facebook_marketplace.json"


def test_scrape_missing_query_returns_error(capsys):
    rc = cli.main(["scrape", "ebay", "--dry-run"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "Provide either --query or --url" in err


def test_scrape_location_required_error(capsys):
    rc = cli.main(["scrape", "facebook", "--query", "bike", "--dry-run"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "requires --location" in err


def test_scrape_unknown_site_error(capsys):
    rc = cli.main(["scrape", "kijiji", "--query", "bike", "--dry-run"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Unknown site" in err


def test_login_command_removed(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["login", "facebook"])
    assert excinfo.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_parse_command_stdout(capsys, fixtures_path):
    rc = cli.main(
        ["parse", "ebay", "--html", str(fixtures_path / "ebay.html"), "--quiet"]
    )
    assert rc == 0
    listings = json.loads(capsys.readouterr().out)
    assert len(listings) == 4
    assert listings[0]["title"] == "Giant Escape 3 Hybrid Bike"
    assert listings[1]["title"] == "Shop on eBay"
    assert listings[2]["price"] == 1250.0
    assert listings[2]["currency"] == "CAD"


def test_parse_command_max_items(capsys, fixtures_path):
    rc = cli.main(
        [
            "parse",
            "cl",
            "--html",
            str(fixtures_path / "craigslist.html"),
            "--max-items",
            "1",
            "--quiet",
        ]
    )
    assert rc == 0
    listings = json.loads(capsys.readouterr().out)
    assert len(listings) == 1
    assert listings[0]["title"] == "Trek Domane AL 2 Road Bike"


def test_parse_command_writes_csv(tmp_path, capsys, fixtures_path):
    output = tmp_path / "parsed.csv"
    rc = cli.main(
        [
            "parse",
            "ebay",
            "--html",
            str(fixtures_path / "ebay.html"),
            "--format",
            "csv",
            "--output",
            str(output),
            "--quiet",
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary == {"listings": 4, "output": str(output)}
    lines = output.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    assert lines[0].startswith("site,title,price,currency")


def test_parse_command_non_json_stdout_rejected(capsys, fixtures_path):
    rc = cli.main(
        [
            "parse",
            "ebay",
            "--html",
            str(fixtures_path / "ebay.html"),
            "--format",
            "csv",
        ]
    )
    assert rc == 1
    assert "--format csv/jsonl requires --output" in capsys.readouterr().err


def test_parse_command_stdin(monkeypatch, capsys, fixture_html):
    monkeypatch.setattr("sys.stdin", io.StringIO(fixture_html("craigslist.html")))
    rc = cli.main(["parse", "cl", "--html", "-", "--quiet"])
    assert rc == 0
    listings = json.loads(capsys.readouterr().out)
    assert len(listings) == 3


def test_parse_command_missing_file(tmp_path, capsys):
    rc = cli.main(["parse", "ebay", "--html", str(tmp_path / "missing.html")])
    assert rc == 1
    assert "HTML file not found" in capsys.readouterr().err


def test_parse_command_config_site_mismatch(tmp_path, capsys, fixtures_path):
    config_path = tmp_path / "facebook.yaml"
    config_path.write_text(
        (CONFIG_DIR / "facebook_marketplace.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    rc = cli.main(
        [
            "parse",
            "ebay",
            "--html",
            str(fixtures_path / "ebay.html"),
            "--config",
            str(config_path),
        ]
    )
    assert rc == 1
    assert "does not match requested site" in capsys.readouterr().err


def test_validate_config_command(capsys):
    rc = cli.main(["validate-config", str(CONFIG_DIR / "ebay.yaml")])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["site"] == "ebay"
    assert payload["base_url"] == "https://www.ebay.ca"
    assert payload["pagination_strategy"] == "url"
    assert payload["default_currency"] == "CAD"
    assert payload["http"]["impersonate"] == "firefox"
    assert payload["http"]["warmup_url"] == "https://www.ebay.ca/"
    assert "title" in payload["fields"]


def test_validate_config_command_invalid(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("site: example\n", encoding="utf-8")
    rc = cli.main(["validate-config", str(bad)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "display_name" in err


def test_version_option(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert __version__ in capsys.readouterr().out


# ---------------------------------------------------------------------------
# scrape + DB persistence
# ---------------------------------------------------------------------------


def test_scrape_command_end_to_end_persists_and_exports(
    monkeypatch, tmp_path, capsys, fixture_html
):
    cards = ebay_cards(fixture_html)
    patch_create(monkeypatch, responder=make_ebay_responder(cards))
    output_dir = tmp_path / "out"
    db_path = tmp_path / "data.db"
    args = [
        "scrape",
        "ebay",
        "-q",
        "road bike",
        "--max-items",
        "10",
        "--format",
        "json",
        "csv",
        "--output-dir",
        str(output_dir),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--db",
        str(db_path),
        "--quiet",
    ]
    rc = cli.main(args)
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["site"] == "ebay"
    assert summary["query_id"] == 1
    assert summary["run_id"] == 1
    assert summary["listings"] == 3
    assert summary["new_listings"] == 3
    assert summary["updated_listings"] == 0
    assert summary["pages_visited"] == 4
    assert summary["warnings"] == []
    assert summary["database"] == str(db_path)
    assert len(summary["outputs"]) == 2

    json_path = Path(summary["outputs"][0])
    csv_path = Path(summary["outputs"][1])
    assert json_path.suffix == ".json"
    assert csv_path.suffix == ".csv"
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["count"] == 3
    assert payload["metadata"]["site"] == "ebay"
    assert len(payload["listings"]) == 3
    assert len(csv_path.read_text(encoding="utf-8").splitlines()) == 4

    db = Database(db_path)
    try:
        queries = db.list_queries()
        assert len(queries) == 1
        assert queries[0]["query"] == "road bike"
        assert queries[0]["listing_count"] == 3
        assert queries[0]["last_status"] == "success"
        runs = db.list_runs()
        assert len(runs) == 1
        assert runs[0]["status"] == "success"
        assert runs[0]["pages_visited"] == 4
        assert runs[0]["listings_new"] == 3
        assert runs[0]["listings_updated"] == 0
        listings = db.list_listings()
        assert {row["title"] for row in listings} == {
            "Giant Escape 3 Hybrid Bike",
            "Trek Domane SL5 Carbon Road Bike",
            "Cannondale Synapse 105 Road Bike",
        }
    finally:
        db.close()

    # A second run updates existing rows instead of duplicating them.
    rc = cli.main(args)
    assert rc == 0
    second = json.loads(capsys.readouterr().out)
    assert second["run_id"] == 2
    assert second["listings"] == 3
    assert second["new_listings"] == 0
    assert second["updated_listings"] == 3
    db = Database(db_path)
    try:
        assert db.stats()["listings"] == 3
        assert db.stats()["queries"] == 1
        assert db.stats()["runs"] == 2
    finally:
        db.close()


def test_scrape_failure_records_error_run(monkeypatch, tmp_path, capsys):
    patch_create(monkeypatch, default="<html><body><p>No cards</p></body></html>")
    db_path = tmp_path / "fail.db"
    rc = cli.main(
        [
            "scrape",
            "ebay",
            "-q",
            "bike",
            "--db",
            str(db_path),
            "--session-dir",
            str(tmp_path / "sessions"),
            "--output-dir",
            str(tmp_path / "out"),
            "--quiet",
        ]
    )
    assert rc == 1
    assert "No listing cards found" in capsys.readouterr().err
    db = Database(db_path)
    try:
        queries = db.list_queries()
        assert queries[0]["last_status"] == "error"
        assert "No listing cards found" in queries[0]["last_error"]
        runs = db.list_runs()
        assert runs[0]["status"] == "error"
        assert "No listing cards found" in runs[0]["error"]
        assert db.stats()["listings"] == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# queries
# ---------------------------------------------------------------------------


def test_queries_add_list_toggle_remove(tmp_path, capsys):
    db_path = tmp_path / "q.db"
    rc = cli.main(
        ["queries", "add", "ebay", "-q", "road bike", "--max-items", "10", "--db", str(db_path)]
    )
    assert rc == 0
    row = json.loads(capsys.readouterr().out)
    assert row["id"] == 1
    assert row["site"] == "ebay"
    assert row["query"] == "road bike"
    assert row["max_items"] == 10
    assert row["active"] == 1

    # Adding the same query is case-insensitive and updates settings.
    rc = cli.main(
        ["queries", "add", "ebay", "-q", "Road Bike", "--max-items", "7", "--db", str(db_path)]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["id"] == 1

    rc = cli.main(["queries", "list", "--db", str(db_path), "--json"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["max_items"] == 7

    rc = cli.main(["queries", "disable", "1", "--db", str(db_path)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"query_id": 1, "active": False}

    rc = cli.main(["queries", "list", "--active", "--db", str(db_path)])
    assert rc == 0
    assert "No saved queries." in capsys.readouterr().out

    rc = cli.main(["queries", "enable", "1", "--db", str(db_path)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"query_id": 1, "active": True}

    rc = cli.main(["queries", "list", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "road bike" in out
    assert "ebay" in out

    rc = cli.main(["queries", "remove", "1", "--db", str(db_path)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"removed": 1}
    rc = cli.main(["queries", "remove", "1", "--db", str(db_path)])
    assert rc == 1
    assert "not found" in capsys.readouterr().err


def test_queries_add_validates_before_saving(tmp_path, capsys):
    db_path = tmp_path / "q.db"
    rc = cli.main(["queries", "add", "facebook", "-q", "bike", "--db", str(db_path)])
    assert rc == 1
    assert "requires --location" in capsys.readouterr().err
    db = Database(db_path)
    try:
        assert db.list_queries() == []
    finally:
        db.close()


def test_queries_run_saved_and_skip_inactive(monkeypatch, tmp_path, capsys, fixture_html):
    cards = ebay_cards(fixture_html)
    patch_create(monkeypatch, responder=make_ebay_responder(cards, first=(0,), later=(0,)))
    db_path = tmp_path / "q.db"
    db = Database(db_path)
    q1 = db.ensure_query(site="ebay", query="road bike", max_items=5, max_pages=1)
    q2 = db.ensure_query(site="ebay", query="mountain bike", max_items=5, max_pages=1)
    db.set_query_active(q2, False)
    db.close()

    rc = cli.main(["queries", "run", "--db", str(db_path), "--quiet"])
    assert rc == 0
    summaries = json.loads(capsys.readouterr().out)
    assert [summary["query_id"] for summary in summaries] == [q1]
    assert summaries[0]["listings"] == 1

    rc = cli.main(["queries", "run", "--all", "--db", str(db_path), "--quiet"])
    assert rc == 0
    summaries = json.loads(capsys.readouterr().out)
    assert [summary["query_id"] for summary in summaries] == [q1, q2]

    rc = cli.main(["queries", "run", str(q2), "--db", str(db_path), "--quiet"])
    assert rc == 0
    summaries = json.loads(capsys.readouterr().out)
    assert [summary["query_id"] for summary in summaries] == [q2]


def test_queries_run_reports_per_query_errors(monkeypatch, tmp_path, capsys, fixture_html):
    cards = ebay_cards(fixture_html)

    def responder(url, referer, warmup):
        if "bad" in url:
            from fakes import make_response

            return make_response("forbidden", status_code=403)
        return make_ebay_responder(cards, first=(0,), later=(0,))(url, referer, warmup)

    patch_create(monkeypatch, responder=responder)
    db_path = tmp_path / "q.db"
    db = Database(db_path)
    good = db.ensure_query(site="ebay", query="good bike", max_items=5, max_pages=1)
    bad = db.ensure_query(site="ebay", query="bad bike", max_items=5, max_pages=1)
    db.close()

    rc = cli.main(["queries", "run", "--db", str(db_path), "--quiet"])
    assert rc == 1
    summaries = json.loads(capsys.readouterr().out)
    assert [s["query_id"] for s in summaries] == [good, bad]
    assert summaries[0]["status"] == "success"
    assert summaries[1]["status"] == "error"
    assert "HTTP 403" in summaries[1]["error"]
    db = Database(db_path)
    try:
        assert db.get_query(bad)["last_status"] == "error"
        assert db.get_query(good)["last_status"] == "success"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# interactive
# ---------------------------------------------------------------------------


def test_interactive_prompts_for_items_and_saves_queries(
    monkeypatch, tmp_path, capsys, fixture_html
):
    cards = ebay_cards(fixture_html)
    patch_create(monkeypatch, responder=make_ebay_responder(cards, first=(0,), later=(0,)))
    answers = iter(["ebay", "", "road bike, mountain bike", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    db_path = tmp_path / "interactive.db"

    rc = cli.main(
        [
            "interactive",
            "--max-pages",
            "1",
            "--show-results",
            "2",
            "--db",
            str(db_path),
            "--session-dir",
            str(tmp_path / "sessions"),
            "--quiet",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "=== ebay: road bike (any location) ===" in out
    assert "=== ebay: mountain bike (any location) ===" in out
    assert "Giant Escape 3 Hybrid Bike" in out
    assert "1 listing(s)" in out

    db = Database(db_path)
    try:
        rows = db.list_queries()
        assert [row["query"] for row in rows] == ["road bike", "mountain bike"]
        assert all(row["active"] == 1 for row in rows)
        assert db.stats()["queries"] == 2
        assert db.stats()["listings"] == 1
        assert db.stats()["runs"] == 2
        assert db.list_queries()[0]["listing_count"] == 1
    finally:
        db.close()


def test_interactive_can_be_specified_by_flags_and_ends_on_eof(
    monkeypatch, tmp_path, capsys, fixture_html
):
    cards = ebay_cards(fixture_html)
    patch_create(monkeypatch, responder=make_ebay_responder(cards, first=(0,), later=(0,)))
    values = iter(["first item", "second item"])

    def fake_input(prompt=""):
        try:
            return next(values)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr("builtins.input", fake_input)
    db_path = tmp_path / "interactive.db"
    rc = cli.main(
        [
            "interactive",
            "--site",
            "ebay",
            "--location",
            "M5V",
            "--max-pages",
            "1",
            "--db",
            str(db_path),
            "--session-dir",
            str(tmp_path / "sessions"),
            "--quiet",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "=== ebay: first item (M5V) ===" in out
    assert "=== ebay: second item (M5V) ===" in out
    db = Database(db_path)
    try:
        rows = db.list_queries()
        assert [row["query"] for row in rows] == ["first item", "second item"]
        assert all(row["location"] == "M5V" for row in rows)
        assert db.stats()["runs"] == 2
    finally:
        db.close()


# ---------------------------------------------------------------------------
# watch
# ---------------------------------------------------------------------------


def test_watch_once_and_iterations(monkeypatch, tmp_path, capsys, fixture_html):
    cards = ebay_cards(fixture_html)
    patch_create(monkeypatch, responder=make_ebay_responder(cards, first=(0,), later=(0,)))
    db_path = tmp_path / "watch.db"
    db = Database(db_path)
    q1 = db.ensure_query(site="ebay", query="road bike", max_items=5, max_pages=1)
    q2 = db.ensure_query(site="ebay", query="mountain bike", max_items=5, max_pages=1)
    db.set_query_active(q2, False)
    db.close()

    rc = cli.main(["watch", "--once", "--db", str(db_path), "--quiet"])
    assert rc == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [line["query_id"] for line in lines] == [q1]
    assert lines[0]["new_listings"] == 1

    sleeps: list[float] = []
    monkeypatch.setattr(cli, "_sleep", sleeps.append)
    rc = cli.main(
        [
            "watch",
            "--iterations",
            "2",
            "--interval",
            "7.5",
            "--db",
            str(db_path),
            "--quiet",
        ]
    )
    assert rc == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [line["query_id"] for line in lines] == [q1, q1]
    assert lines[0]["new_listings"] == 0
    assert lines[0]["updated_listings"] == 1
    assert sleeps == [7.5]

    db = Database(db_path)
    try:
        runs = db.list_runs()
        assert len(runs) == 3
        assert db.stats()["listings"] == 1
    finally:
        db.close()


def test_watch_continues_after_query_error(monkeypatch, tmp_path, capsys, fixture_html):
    cards = ebay_cards(fixture_html)

    def responder(url, referer, warmup):
        if "bad" in url:
            from fakes import make_response

            return make_response("forbidden", status_code=403)
        return make_ebay_responder(cards, first=(0,), later=(0,))(url, referer, warmup)

    patch_create(monkeypatch, responder=responder)
    db_path = tmp_path / "watch.db"
    db = Database(db_path)
    good = db.ensure_query(site="ebay", query="good", max_items=5, max_pages=1)
    bad = db.ensure_query(site="ebay", query="bad", max_items=5, max_pages=1)
    db.close()

    rc = cli.main(["watch", "--once", "--db", str(db_path), "--quiet"])
    assert rc == 1
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    by_id = {line["query_id"]: line for line in lines}
    assert by_id[good]["status"] == "success"
    assert by_id[bad]["status"] == "error"
    assert "HTTP 403" in by_id[bad]["error"]


def test_watch_requires_active_queries(tmp_path, capsys):
    rc = cli.main(["watch", "--once", "--db", str(tmp_path / "empty.db"), "--quiet"])
    assert rc == 1
    assert "No saved active queries" in capsys.readouterr().err


def test_watch_unknown_id_errors(tmp_path, capsys):
    rc = cli.main(["watch", "99", "--once", "--db", str(tmp_path / "w.db"), "--quiet"])
    assert rc == 1
    assert "Query #99 not found" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# items / runs
# ---------------------------------------------------------------------------


def seed_items_db(db_path: Path) -> int:
    db = Database(db_path)
    try:
        qid = db.ensure_query(site="ebay", query="bike", max_items=10)
        cl_qid = db.ensure_query(site="craigslist", query="bike", max_items=10)
        db.record_listing(
            qid,
            Listing(
                site="ebay",
                title="Trek Road Bike",
                url="https://www.ebay.ca/itm/111",
                price=1200.0,
                currency="CAD",
                price_raw="C$1,200",
                location="Toronto, ON",
                listing_id="111",
            ),
        )
        db.record_listing(
            qid,
            Listing(
                site="ebay",
                title="Budget Commuter Bike",
                url="https://www.ebay.ca/itm/222",
                price=200.0,
                currency="CAD",
                price_raw="C$200",
                location="Ottawa, ON",
                listing_id="222",
            ),
        )
        db.record_listing(
            cl_qid,
            Listing(
                site="craigslist",
                title="Vintage Road Bike",
                url="https://sfbay.craigslist.org/view/d/bike/333",
                price=300.0,
                price_raw="$300",
                location="Berkeley",
                listing_id="333",
            ),
        )
        return qid
    finally:
        db.close()


def test_items_table_json_filters_and_exports(tmp_path, capsys):
    db_path = tmp_path / "items.db"
    qid = seed_items_db(db_path)

    rc = cli.main(["items", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Trek Road Bike" in out
    assert "Vintage Road Bike" in out

    rc = cli.main(["items", "--db", str(db_path), "--json"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 3

    rc = cli.main(["items", "--db", str(db_path), "--json", "--search", "road bike"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert {row["title"] for row in rows} == {"Trek Road Bike", "Vintage Road Bike"}

    rc = cli.main(
        [
            "items",
            "--db",
            str(db_path),
            "--json",
            "--min-price",
            "250",
            "--max-price",
            "1000",
        ]
    )
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["title"] for row in rows] == ["Vintage Road Bike"]

    rc = cli.main(["items", "--db", str(db_path), "--json", "--site", "ebay"])
    assert rc == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 2

    rc = cli.main(["items", "--db", str(db_path), "--json", "--query-id", str(qid)])
    assert rc == 0
    assert len(json.loads(capsys.readouterr().out)) == 2  # linked listings only

    rc = cli.main(["items", "--db", str(db_path), "--json", "--limit", "1", "--offset", "1"])
    assert rc == 0
    assert len(json.loads(capsys.readouterr().out)) == 1

    # Exports
    csv_path = tmp_path / "items.csv"
    rc = cli.main(
        ["items", "--db", str(db_path), "--format", "csv", "--output", str(csv_path)]
    )
    assert rc == 0
    export_summary = json.loads(capsys.readouterr().out)
    assert export_summary["format"] == "csv"
    assert export_summary["listings"] == 3
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("id,site,title,url,price,currency")

    jsonl_path = tmp_path / "items.jsonl"
    rc = cli.main(
        ["items", "--db", str(db_path), "-f", "jsonl", "-o", str(jsonl_path)]
    )
    assert rc == 0
    assert len(jsonl_path.read_text(encoding="utf-8").splitlines()) == 3

    json_path = tmp_path / "items.json"
    rc = cli.main(["items", "--db", str(db_path), "-o", str(json_path)])
    assert rc == 0
    exported = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(exported) == 3
    assert "extra" in exported[0]


def test_items_errors_and_empty(tmp_path, capsys):
    db_path = tmp_path / "empty-items.db"
    rc = cli.main(["items", "--db", str(db_path)])
    assert rc == 0
    assert "No listings found." in capsys.readouterr().out

    rc = cli.main(["items", "--db", str(db_path), "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == []

    rc = cli.main(["items", "--db", str(db_path), "--json", "--format", "csv", "-o", "x"])
    assert rc == 1
    assert "not both" in capsys.readouterr().err

    rc = cli.main(["items", "--db", str(db_path), "--format", "csv"])
    assert rc == 1
    assert "--output is required" in capsys.readouterr().err

    rc = cli.main(["items", "--db", str(db_path), "--min-price", "10", "--max-price", "5"])
    assert rc == 1
    assert "--min-price cannot be greater" in capsys.readouterr().err


def test_runs_command_table_and_json(tmp_path, capsys):
    db_path = tmp_path / "runs.db"
    db = Database(db_path)
    qid = db.ensure_query(site="ebay", query="bike")
    run_id = db.start_run(qid, site="ebay", query="bike")
    db.finish_run(run_id, status="success", pages_visited=2, listings_found=4, listings_new=3)
    db.close()

    rc = cli.main(["runs", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ebay" in out
    assert "success" in out

    rc = cli.main(["runs", "--db", str(db_path), "--json"])
    assert rc == 0
    runs = json.loads(capsys.readouterr().out)
    assert len(runs) == 1
    assert runs[0]["listings_new"] == 3
    assert runs[0]["warnings"] == []

    rc = cli.main(["runs", "--db", str(tmp_path / "none.db")])
    assert rc == 0
    assert "No runs recorded." in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cookies
# ---------------------------------------------------------------------------


def test_cookies_import_show_clear(tmp_path, capsys):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("Cookie: c_user=123; xs=secret\n", encoding="utf-8")
    sessions = tmp_path / "sessions"

    rc = cli.main(
        [
            "cookies",
            "import",
            "facebook",
            str(cookie_file),
            "--session-dir",
            str(sessions),
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["site"] == "facebook_marketplace"
    assert summary["format"] == "header"
    assert summary["cookies"] == 2
    assert summary["domains"] == [".facebook.com"]
    target = Path(summary["session_file"])
    assert target == sessions / "facebook_marketplace.json"
    assert target.is_file()
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert {cookie["name"] for cookie in saved["cookies"]} == {"c_user", "xs"}
    assert all(cookie["domain"] == ".facebook.com" for cookie in saved["cookies"])

    rc = cli.main(["cookies", "show", "facebook", "--session-dir", str(sessions)])
    assert rc == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["exists"] is True
    assert [cookie["name"] for cookie in shown["cookies"]] == ["c_user", "xs"]
    assert "value" not in shown["cookies"][0]
    assert shown["site"] == "facebook_marketplace"

    rc = cli.main(["cookies", "clear", "facebook", "--session-dir", str(sessions)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["removed"] is True
    assert not target.exists()

    rc = cli.main(["cookies", "show", "facebook", "--session-dir", str(sessions)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["exists"] is False


def test_cookies_import_errors(tmp_path, capsys):
    missing = tmp_path / "missing.txt"
    rc = cli.main(["cookies", "import", "ebay", str(missing), "--session-dir", str(tmp_path)])
    assert rc == 1
    assert "Cookie file not found" in capsys.readouterr().err

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    rc = cli.main(["cookies", "import", "ebay", str(empty), "--session-dir", str(tmp_path)])
    assert rc == 1
    assert "empty" in capsys.readouterr().err

    no_cookies = tmp_path / "bad.json"
    no_cookies.write_text('{"cookies": []}', encoding="utf-8")
    rc = cli.main(["cookies", "import", "ebay", str(no_cookies), "--session-dir", str(tmp_path)])
    assert rc == 1
    assert "No cookies found" in capsys.readouterr().err

    rc = cli.main(["cookies", "show", "ebay", "--config", str(tmp_path / "missing.yaml")])
    assert rc == 1


def test_cookies_help_without_subcommand(capsys):
    rc = cli.main(["cookies"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "import" in out
    assert "show" in out
    assert "clear" in out


# ---------------------------------------------------------------------------
# interactive web UI command
# ---------------------------------------------------------------------------


def test_ui_command_options_and_open(monkeypatch, tmp_path, capsys):
    calls = {}
    opened = []

    def fake_serve_ui(db_path, *, host, port, session_dir, logger):
        calls.update(
            db_path=db_path,
            host=host,
            port=port,
            session_dir=session_dir,
            logger=logger,
        )

    monkeypatch.setattr(cli, "serve_ui", fake_serve_ui)
    monkeypatch.setattr(cli.webbrowser, "open", opened.append)
    db_path = tmp_path / "ui.db"
    sessions = tmp_path / "sessions"

    rc = cli.main(
        [
            "ui",
            "--db",
            str(db_path),
            "--host",
            "127.0.0.1",
            "--port",
            "9999",
            "--session-dir",
            str(sessions),
            "--open",
            "--quiet",
        ]
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert f"Web UI: http://127.0.0.1:9999/ (database: {db_path})" in out
    assert calls["db_path"] == db_path
    assert calls["host"] == "127.0.0.1"
    assert calls["port"] == 9999
    assert calls["session_dir"] == str(sessions)
    assert calls["logger"].name
    assert opened == ["http://127.0.0.1:9999/"]


def test_ui_command_defaults_and_dashboard_alias(monkeypatch, tmp_path, capsys):
    calls = []
    opened = []

    def fake_serve_ui(db_path, *, host, port, session_dir, logger):
        calls.append((db_path, host, port, session_dir))

    monkeypatch.setattr(cli, "serve_ui", fake_serve_ui)
    monkeypatch.setattr(cli.webbrowser, "open", opened.append)
    db_path = tmp_path / "alias.db"

    rc = cli.main(["dashboard", "--db", str(db_path), "--quiet"])

    assert rc == 0
    assert calls == [(db_path, "127.0.0.1", 8765, None)]
    assert opened == []
    out = capsys.readouterr().out
    assert f"Web UI: http://127.0.0.1:8765/ (database: {db_path})" in out
    help_text = cli.build_parser().format_help()
    assert " ui " in help_text and "dashboard" in help_text


def test_ui_command_tolerates_browser_open_failure(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "serve_ui", lambda *args, **kwargs: None)

    def fail_open(url):
        raise RuntimeError("no desktop")

    monkeypatch.setattr(cli.webbrowser, "open", fail_open)
    rc = cli.main(["ui", "--db", str(tmp_path / "x.db"), "--open", "--quiet"])
    assert rc == 0
    assert "Web UI: http://127.0.0.1:8765/" in capsys.readouterr().out


def test_cli_export_fields_match_db():
    from webscraper.db import DB_EXPORT_FIELDS

    assert cli.DB_EXPORT_FIELDS == DB_EXPORT_FIELDS
