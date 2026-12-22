"""CLI tests (no browser required)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fakes import FakeBrowser, FakePage
from webscraper import __version__, cli
from webscraper.config import CONFIG_DIR
from webscraper.selector import make_soup
from webscraper.sites.registry import create_scraper as real_create_scraper


def test_sites_command_text(capsys):
    rc = cli.main(["sites"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "facebook_marketplace (Facebook Marketplace)" in out
    assert "aliases: facebook, fb" in out
    assert "login: yes" in out
    assert "pagination: scroll" in out
    assert "ebay (eBay)" in out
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


def test_dry_run_ebay(capsys):
    rc = cli.main(["scrape", "ebay", "-q", "road bike", "-l", "M5V", "--dry-run"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["site"] == "ebay"
    assert payload["start_url"] == (
        "https://www.ebay.com/sch/i.html?_nkw=road+bike&_ipg=60&_stpos=M5V"
    )
    assert payload["pagination_strategy"] == "url"
    assert payload["requires_login"] is False
    assert payload["session_file"].endswith("ebay.json")
    assert payload["max_items"] == 50
    assert payload["max_pages"] == 5
    assert payload["dry_run"] is True


def test_dry_run_facebook_alias(capsys):
    rc = cli.main(
        ["scrape", "fb", "--query", "bike", "--location", "toronto", "--dry-run"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["site"] == "facebook_marketplace"
    assert payload["start_url"] == (
        "https://www.facebook.com/marketplace/toronto/search?query=bike"
    )
    assert payload["pagination_strategy"] == "scroll"
    assert payload["requires_login"] is True
    assert payload["session_file"].endswith("facebook_marketplace.json")
    assert payload["max_pages"] == 15


def test_dry_run_craigslist_short_flags(capsys):
    rc = cli.main(["scrape", "cl", "-q", "bike", "-l", "sfbay", "--dry-run"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["site"] == "craigslist"
    assert payload["start_url"] == (
        "https://sfbay.craigslist.org/search/sss?query=bike"
    )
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
            "--dry-run",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["max_items"] == 5
    assert payload["max_pages"] == 2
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


def test_parse_command_stdout(capsys, fixtures_path):
    rc = cli.main(
        ["parse", "ebay", "--html", str(fixtures_path / "ebay.html"), "--quiet"]
    )
    assert rc == 0
    listings = json.loads(capsys.readouterr().out)
    assert len(listings) == 4
    assert listings[0]["title"] == "Shop on eBay"
    assert listings[1]["price"] == 1250.0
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
    assert payload["pagination_strategy"] == "url"
    assert payload["default_currency"] == "USD"
    assert "title" in payload["fields"]


def test_validate_config_command_invalid(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("site: example\n", encoding="utf-8")
    rc = cli.main(["validate-config", str(bad)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "error:" in err
    assert "display_name" in err


def test_login_without_login_url_errors_without_browser(capsys):
    rc = cli.main(["login", "ebay"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "does not define session.login_url" in err


def test_version_option(capsys):
    try:
        cli.main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("--version should exit")
    assert __version__ in capsys.readouterr().out


def test_scrape_command_end_to_end_with_fake_browser(
    monkeypatch, tmp_path, capsys, fixture_html
):
    soup = make_soup(fixture_html("ebay.html"))
    cards = [str(node) for node in soup.select("li.s-item")] + [
        str(node) for node in soup.select("li.s-card")
    ]

    def html_for(url: str) -> str:
        pgn = int(parse_qs(urlsplit(url).query).get("_pgn", ["1"])[0])
        selected = [cards[0], cards[1], cards[2]] if pgn == 1 else [cards[2], cards[3]]
        return "<html><body><ul>" + "".join(selected) + "</ul></body></html>"

    page = FakePage(html_for)

    def fake_create(site, **kwargs):
        return real_create_scraper(
            site,
            browser=FakeBrowser(page),
            sleeper=lambda seconds: None,
            **kwargs,
        )

    monkeypatch.setattr(cli, "create_scraper", fake_create)
    output_dir = tmp_path / "out"
    rc = cli.main(
        [
            "scrape",
            "ebay",
            "-q",
            "road bike",
            "--format",
            "json",
            "csv",
            "--output-dir",
            str(output_dir),
            "--session-dir",
            str(tmp_path / "sessions"),
            "--quiet",
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["site"] == "ebay"
    assert summary["listings"] == 3
    assert summary["pages_visited"] == 4
    assert summary["warnings"] == []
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
