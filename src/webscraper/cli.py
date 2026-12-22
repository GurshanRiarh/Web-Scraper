"""Command-line interface for the HTTP scraper and SQLite database."""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from . import __version__
from .config import load_builtin_config, load_site_config
from .cookies import load_cookie_file, load_session_file, save_session_file
from .db import DB_EXPORT_FIELDS, Database, default_db_path
from .exceptions import ScraperError, ValidationError
from .exporters import FORMATS, export_result, write_listings
from .http_client import HttpSettings
from .logging_utils import setup_logging
from .models import Listing, ScrapeRequest, ScrapeResult
from .parser import parse_listings_from_html
from .sites.registry import (
    available_site_keys,
    available_sites,
    canonical_site_name,
    create_scraper,
    describe_sites,
)
from .webui import DEFAULT_HOST, DEFAULT_PORT, serve_ui

_sleep = time.sleep


# ---------------------------------------------------------------------------
# Parser construction
# ---------------------------------------------------------------------------


def _add_logging_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    group.add_argument("--quiet", action="store_true", help="Only log errors.")


def _add_db_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        default=None,
        help=(
            "SQLite database path "
            f"(default: ${'WEBSCRAPER_DB'} or {default_db_path()})."
        ),
    )


def _add_http_flags(parser: argparse.ArgumentParser, *, save_session: bool = True) -> None:
    parser.add_argument(
        "--impersonate",
        default=None,
        help="HTTP browser impersonation profile (chrome, firefox, safari, edge, ...).",
    )
    parser.add_argument(
        "--proxy",
        default=None,
        help="Optional proxy URL, e.g. http://host:port or socks5://host:port.",
    )
    parser.add_argument(
        "--session-dir",
        default=None,
        help="Directory for session/cookie files (overrides the config's state_file path).",
    )
    if save_session:
        parser.add_argument(
            "--no-save-session",
            action="store_true",
            help="Do not write cookies back to the session file after scraping.",
        )


def _add_query_identity_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("site", help="Site name or alias (e.g. facebook, ebay, craigslist).")
    parser.add_argument("-q", "--query", help="Search query (e.g. 'road bike').")
    parser.add_argument(
        "-l",
        "--location",
        help=(
            "Location hint. Facebook: Marketplace slug (toronto). "
            "Craigslist: region subdomain (sfbay). eBay: optional postal code."
        ),
    )
    parser.add_argument("--url", help="Direct search results URL (alternative to --query).")
    parser.add_argument(
        "--max-items",
        type=int,
        default=50,
        help="Maximum number of listings to collect (default: 50).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Override the site's page limit.",
    )


def _build_scrape_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "scrape",
        help="Scrape listings from a site and store them in the SQLite database.",
        description=(
            "Scrape listings over HTTP (no browser automation), persist the query and "
            "listings in SQLite, and optionally export JSON/JSONL/CSV files. "
            f"Sites/aliases: {', '.join(available_site_keys())}."
        ),
    )
    _add_query_identity_args(parser)
    parser.add_argument("--config", help="Path to a custom site YAML config.")
    _add_http_flags(parser)
    _add_db_flag(parser)
    parser.add_argument(
        "-f",
        "--format",
        nargs="+",
        choices=list(FORMATS),
        default=["json"],
        help="Export format(s): json, csv, jsonl (default: json).",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default="outputs",
        help="Directory for exported files (default: outputs).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Validate the request and print the resolved start URL "
            "without making network requests or writing to the database."
        ),
    )
    _add_logging_flags(parser)
    parser.set_defaults(func=cmd_scrape)


def _build_interactive_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "interactive",
        help="Prompt for item names, scrape them, and show results while saving to SQLite.",
        description=(
            "Type one or more item names (comma-separated or one prompt per item). "
            "Every query and listing is saved to the database as it arrives."
        ),
    )
    parser.add_argument(
        "-s",
        "--site",
        default=None,
        help="Site name or alias; prompted if omitted.",
    )
    parser.add_argument(
        "-l",
        "--location",
        default=None,
        help="Location hint; prompted if omitted.",
    )
    parser.add_argument("--max-items", type=int, default=50, help="Items per query (default: 50).")
    parser.add_argument("--max-pages", type=int, default=None, help="Override the page limit.")
    parser.add_argument(
        "--show-results",
        type=int,
        default=20,
        help="Maximum listings to print per query (default: 20; all are stored in SQLite).",
    )
    parser.add_argument("--config", help="Path to a custom site YAML config.")
    _add_http_flags(parser, save_session=False)
    _add_db_flag(parser)
    _add_logging_flags(parser)
    parser.set_defaults(func=cmd_interactive)


def _build_watch_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "watch",
        help="Re-run saved active queries on an interval so the database keeps updating.",
    )
    parser.add_argument(
        "ids",
        nargs="*",
        type=int,
        help="Specific saved query IDs to run (default: all active saved queries).",
    )
    parser.add_argument(
        "-s",
        "--site",
        default=None,
        help="Only run active queries for this site.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=300.0,
        help="Seconds between watch cycles (default: 300).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=0,
        help="Number of cycles to run (0 = forever, default: 0).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one watch cycle and exit.",
    )
    parser.add_argument("--config", help="Path to a custom site YAML config.")
    _add_http_flags(parser, save_session=False)
    _add_db_flag(parser)
    _add_logging_flags(parser)
    parser.set_defaults(func=cmd_watch)


def _build_queries_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "queries",
        help="Manage saved queries stored in SQLite.",
    )
    parser.set_defaults(
        func=cmd_queries,
        queries_command="list",
        db=None,
        json=False,
        active=False,
        site=None,
    )
    qsub = parser.add_subparsers(dest="queries_command")

    list_p = qsub.add_parser("list", help="List saved queries.")
    list_p.add_argument("--json", action="store_true", help="Output JSON.")
    list_p.add_argument("--active", action="store_true", help="Show only active queries.")
    list_p.add_argument("--site", help="Filter by site name or alias.")
    _add_db_flag(list_p)
    list_p.set_defaults(func=cmd_queries)

    add_p = qsub.add_parser("add", help="Save a query (and optionally validate it) without running it.")
    _add_query_identity_args(add_p)
    add_p.add_argument("--config", help="Path to a custom site YAML config.")
    _add_db_flag(add_p)
    add_p.set_defaults(func=cmd_queries)

    remove_p = qsub.add_parser("remove", help="Remove a saved query.")
    remove_p.add_argument("query_id", type=int, help="Saved query ID.")
    _add_db_flag(remove_p)
    remove_p.set_defaults(func=cmd_queries)

    for name, help_text in (("enable", "Enable a saved query."), ("disable", "Disable a saved query.")):
        toggle_p = qsub.add_parser(name, help=help_text)
        toggle_p.add_argument("query_id", type=int, help="Saved query ID.")
        _add_db_flag(toggle_p)
        toggle_p.set_defaults(func=cmd_queries)

    run_p = qsub.add_parser("run", help="Run selected saved queries once.")
    run_p.add_argument("ids", nargs="*", type=int, help="Query IDs to run.")
    run_p.add_argument("--all", action="store_true", help="Run all saved queries, including inactive ones.")
    run_p.add_argument("-s", "--site", help="Only run saved queries for this site.")
    run_p.add_argument("--config", help="Path to a custom site YAML config.")
    _add_http_flags(run_p, save_session=False)
    _add_db_flag(run_p)
    _add_logging_flags(run_p)
    run_p.set_defaults(func=cmd_queries)


def _build_items_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "items",
        help="Browse, search and export listings stored in the SQLite database.",
    )
    parser.add_argument("--site", help="Filter by site name or alias.")
    parser.add_argument("--query-id", type=int, help="Filter listings linked to this saved query ID.")
    parser.add_argument("-s", "--search", help="Search title, location and price text.")
    parser.add_argument("--min-price", type=float, help="Minimum numeric price.")
    parser.add_argument("--max-price", type=float, help="Maximum numeric price.")
    parser.add_argument("--limit", type=int, default=50, help="Maximum rows (default: 50).")
    parser.add_argument("--offset", type=int, default=0, help="Rows to skip (default: 0).")
    parser.add_argument("--json", action="store_true", help="Print matching rows as JSON.")
    parser.add_argument(
        "-f",
        "--format",
        choices=list(FORMATS),
        default=None,
        help="Export format for --output (json, csv, jsonl).",
    )
    parser.add_argument("-o", "--output", help="Write matching rows to this file.")
    _add_db_flag(parser)
    parser.set_defaults(func=cmd_items)


def _build_runs_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("runs", help="Show recorded scrape runs.")
    parser.add_argument("--query-id", type=int, help="Filter by saved query ID.")
    parser.add_argument("--limit", type=int, default=20, help="Maximum runs (default: 20).")
    parser.add_argument("--json", action="store_true", help="Output JSON.")
    _add_db_flag(parser)
    parser.set_defaults(func=cmd_runs)


def _build_cookies_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "cookies",
        help="Import browser cookies or inspect/clear a saved HTTP session.",
    )
    parser.set_defaults(func=lambda args: (parser.print_help() or 0))
    csub = parser.add_subparsers(dest="cookies_command")

    imp = csub.add_parser(
        "import",
        help="Import cookies.txt / Playwright storage JSON / cookie JSON / Cookie header.",
    )
    imp.add_argument("site", help="Site name or alias (e.g. facebook, ebay, craigslist).")
    imp.add_argument("file", help="Cookie file to import.")
    imp.add_argument("--domain", default=None, help="Cookie domain for raw header files.")
    imp.add_argument("--config", help="Path to a custom site YAML config.")
    imp.add_argument("--session-dir", default=None, help="Directory for the saved session file.")
    imp.set_defaults(func=cmd_cookies)

    show = csub.add_parser("show", help="Show cookie metadata in the saved session (values hidden).")
    show.add_argument("site", help="Site name or alias.")
    show.add_argument("--config", help="Path to a custom site YAML config.")
    show.add_argument("--session-dir", default=None, help="Directory for the saved session file.")
    show.set_defaults(func=cmd_cookies)

    clear = csub.add_parser("clear", help="Delete a site's saved session file.")
    clear.add_argument("site", help="Site name or alias.")
    clear.add_argument("--config", help="Path to a custom site YAML config.")
    clear.add_argument("--session-dir", default=None, help="Directory for the saved session file.")
    clear.set_defaults(func=cmd_cookies)


def _build_ui_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "ui",
        aliases=["dashboard"],
        help="Serve the local interactive web UI for scraping and browsing listings.",
        description=(
            "Start the local web UI bound to 127.0.0.1 by default. It can run "
            "scrapes, manage saved queries, browse/export listings, inspect runs "
            "and import or clear cookies. It has no authentication; keep it on "
            "localhost unless you understand the risk of exposing it."
        ),
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Bind host (default: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Port (default: {DEFAULT_PORT}).",
    )
    _add_db_flag(parser)
    parser.add_argument(
        "--session-dir",
        default=None,
        help="Directory for session/cookie files (overrides the config's state_file path).",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        dest="open_browser",
        help="Open the web UI in the default browser after starting the server.",
    )
    _add_logging_flags(parser)
    parser.set_defaults(func=cmd_ui)


def _build_sites_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("sites", help="List supported sites and their config summary.")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    parser.set_defaults(func=cmd_sites)


def _build_parse_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "parse",
        help="Parse a saved HTML file offline with a site's selectors (no network access).",
    )
    parser.add_argument("site", help="Site name or alias.")
    parser.add_argument("--html", required=True, help="Path to a saved HTML file, or - for stdin.")
    parser.add_argument(
        "--base-url",
        default=None,
        help="Base URL used to resolve relative links (defaults to the site's base_url).",
    )
    parser.add_argument("--config", help="Path to a custom site YAML config.")
    parser.add_argument("--max-items", type=int, default=None, help="Limit parsed listings.")
    parser.add_argument(
        "-f",
        "--format",
        choices=list(FORMATS),
        default="json",
        help="Output format when --output is used (default: json).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Write parsed listings to this file instead of printing JSON to stdout.",
    )
    _add_logging_flags(parser)
    parser.set_defaults(func=cmd_parse)


def _build_validate_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("validate-config", help="Validate a site YAML config file.")
    parser.add_argument("path", help="Path to a site YAML config.")
    parser.set_defaults(func=cmd_validate_config)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="webscraper",
        description=(
            "Config-driven HTTP marketplace scraper with SQLite persistence, "
            "saved queries, watch mode and a local interactive web UI."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command")
    _build_scrape_parser(subparsers)
    _build_interactive_parser(subparsers)
    _build_watch_parser(subparsers)
    _build_queries_parser(subparsers)
    _build_items_parser(subparsers)
    _build_runs_parser(subparsers)
    _build_cookies_parser(subparsers)
    _build_ui_parser(subparsers)
    _build_sites_parser(subparsers)
    _build_parse_parser(subparsers)
    _build_validate_parser(subparsers)
    return parser


# ---------------------------------------------------------------------------
# Formatting and execution helpers
# ---------------------------------------------------------------------------


def _print_table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> None:
    rendered = [["" if cell is None else str(cell) for cell in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in rendered:
        for index, cell in enumerate(row):
            if index < len(widths):
                widths[index] = max(widths[index], len(cell))
    print("  ".join(header.ljust(widths[i]) for i, header in enumerate(headers)).rstrip())
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rendered:
        cells = [
            (row[i] if i < len(row) else "").ljust(widths[i]) for i in range(len(headers))
        ]
        print("  ".join(cells).rstrip())


def _short(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _display_price(price: Any, currency: Optional[str], fallback: Optional[str] = "") -> str:
    if price is None:
        return fallback or ""
    if isinstance(price, (int, float)):
        text = f"{float(price):.2f}".rstrip("0").rstrip(".")
    else:
        text = str(price)
    return f"{currency} {text}" if currency else text


def _display_listing_price(listing: Listing) -> str:
    return _display_price(listing.price, listing.currency, listing.price_raw or "")


def _prompt_line(label: str, default: Optional[str] = None) -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or (default or "")


@dataclass
class QueryRun:
    query_id: int
    run_id: int
    query_row: dict[str, Any]
    result: ScrapeResult
    new_listings: int
    updated_listings: int


def _execute_query(
    db: Database,
    query_row: dict[str, Any],
    *,
    logger: Any,
    http_settings: HttpSettings,
    config_path: Optional[str] = None,
    session_dir: Optional[str] = None,
    adapter: Any = None,
) -> QueryRun:
    """Run one stored query, committing each listing to SQLite as it arrives."""
    query_id = int(query_row["id"])
    site = query_row["site"]
    query = query_row.get("query") or None
    location = query_row.get("location") or None
    url = query_row.get("url") or None
    try:
        if adapter is None:
            adapter = create_scraper(
                site,
                config_path=config_path,
                http_settings=http_settings,
                logger=logger,
                session_dir=session_dir,
            )
        request = ScrapeRequest(
            site=site,
            query=query,
            location=location,
            url=url,
            max_items=int(query_row.get("max_items") or 50),
            max_pages=query_row.get("max_pages"),
        )
        adapter.resolve_start_url(request)
    except Exception as exc:
        db.update_query_status(query_id, status="error", error=str(exc))
        raise

    run_id = db.start_run(
        query_id,
        site=site,
        query=query or "",
        location=location or "",
        url=url or "",
    )
    seen: set[str] = set()
    new_count = 0
    updated_count = 0

    def on_listing(listing: Listing) -> None:
        nonlocal new_count, updated_count
        key = listing.dedupe_key()
        if key in seen:
            return
        seen.add(key)
        if db.record_listing(query_id, listing):
            new_count += 1
        else:
            updated_count += 1

    try:
        result = adapter.scrape(request, on_listing=on_listing)
    except Exception as exc:
        db.finish_run(
            run_id,
            status="error",
            listings_new=new_count,
            listings_updated=updated_count,
            error=str(exc),
        )
        db.update_query_status(query_id, status="error", error=str(exc))
        raise

    db.finish_run(
        run_id,
        status="success",
        pages_visited=result.pages_visited,
        listings_found=len(result.listings),
        listings_new=new_count,
        listings_updated=updated_count,
        warnings=result.warnings,
    )
    db.update_query_status(query_id, status="success", error=None)
    return QueryRun(
        query_id=query_id,
        run_id=run_id,
        query_row=query_row,
        result=result,
        new_listings=new_count,
        updated_listings=updated_count,
    )


def _outcome_summary(outcome: QueryRun) -> dict[str, Any]:
    row = outcome.query_row
    result = outcome.result
    return {
        "query_id": outcome.query_id,
        "run_id": outcome.run_id,
        "site": result.site,
        "query": row.get("query") or "",
        "url": row.get("url") or "",
        "location": row.get("location") or "",
        "status": "success",
        "listings": len(result.listings),
        "new_listings": outcome.new_listings,
        "updated_listings": outcome.updated_listings,
        "pages_visited": result.pages_visited,
        "duration_seconds": round(result.duration_seconds, 2),
        "warnings": list(result.warnings),
    }


def _error_summary(row: dict[str, Any], exc: BaseException) -> dict[str, Any]:
    return {
        "query_id": row.get("id"),
        "site": row.get("site"),
        "query": row.get("query") or row.get("url") or "",
        "location": row.get("location") or "",
        "status": "error",
        "error": str(exc),
    }


def _write_listing_rows(rows: list[dict[str, Any]], path: str | Path, fmt: str) -> Path:
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "json":
            target.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        elif fmt == "jsonl":
            with target.open("w", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        elif fmt == "csv":
            with target.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(
                    handle, fieldnames=list(DB_EXPORT_FIELDS), lineterminator="\n"
                )
                writer.writeheader()
                for row in rows:
                    out = {field: row.get(field) for field in DB_EXPORT_FIELDS}
                    out["extra"] = json.dumps(row.get("extra") or {}, ensure_ascii=False, sort_keys=True)
                    writer.writerow({key: ("" if value is None else value) for key, value in out.items()})
        else:
            raise ValidationError(f"Unsupported export format: {fmt!r}.")
    except OSError as exc:
        raise ScraperError(f"Could not write {path}: {exc}") from exc
    return target


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_scrape(args: argparse.Namespace) -> int:
    logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
    site = canonical_site_name(args.site)
    settings = HttpSettings(
        impersonate=args.impersonate,
        proxy=args.proxy,
        save_session=not args.no_save_session,
    )
    adapter = create_scraper(
        site,
        config_path=args.config,
        http_settings=settings,
        logger=logger,
        session_dir=args.session_dir,
    )
    request = ScrapeRequest(
        site=site,
        query=args.query,
        location=args.location,
        url=args.url,
        max_items=args.max_items,
        max_pages=args.max_pages,
    )
    start_url = adapter.resolve_start_url(request)

    if args.dry_run:
        payload = {
            "site": site,
            "start_url": start_url,
            "pagination_strategy": adapter.config.pagination.strategy,
            "requires_login": adapter.config.session.requires_login,
            "session_file": str(adapter.state_file_path()),
            "impersonate": settings.impersonate or adapter.config.http.impersonate,
            "max_items": request.max_items,
            "max_pages": adapter.effective_max_pages(request),
            "database": str(Path(args.db).expanduser() if args.db else default_db_path()),
            "dry_run": True,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    db = Database(args.db)
    try:
        query_id = db.ensure_query(
            site=site,
            query=args.query,
            location=args.location,
            url=args.url,
            max_items=args.max_items,
            max_pages=args.max_pages,
        )
        row = db.get_query(query_id)
        if row is None:  # pragma: no cover - defensive
            raise ScraperError(f"Saved query #{query_id} disappeared.")
        outcome = _execute_query(
            db,
            row,
            logger=logger,
            http_settings=settings,
            config_path=args.config,
            session_dir=args.session_dir,
            adapter=adapter,
        )
        written = export_result(outcome.result, args.format, args.output_dir)
        summary = _outcome_summary(outcome)
        summary["outputs"] = [str(path) for path in written]
        summary["database"] = str(db.path)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    finally:
        db.close()


def _print_interactive_results(outcome: QueryRun, show: int) -> None:
    row = outcome.query_row
    result = outcome.result
    location = row.get("location") or "any location"
    print(
        f"\n=== {result.site}: {row.get('query') or row.get('url')} ({location}) ===\n"
        f"{len(result.listings)} listing(s) | {outcome.new_listings} new | "
        f"{outcome.updated_listings} updated | pages: {result.pages_visited}"
    )
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if not result.listings:
        print("No listings found.")
        return
    limit = max(0, int(show))
    for listing in result.listings[:limit]:
        price = _display_listing_price(listing)
        where = f" | {listing.location}" if listing.location else ""
        print(f"- {price} | {listing.title}{where}")
        if listing.url:
            print(f"  {listing.url}")
    if len(result.listings) > limit:
        print(
            f"... and {len(result.listings) - limit} more stored in the database "
            "(see `webscraper items` or the web UI)."
        )


def cmd_interactive(args: argparse.Namespace) -> int:
    logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
    settings = HttpSettings(
        impersonate=args.impersonate,
        proxy=args.proxy,
        save_session=True,
    )

    if args.site:
        site = canonical_site_name(args.site)
    else:
        while True:
            try:
                raw_site = _prompt_line(f"Site ({', '.join(available_sites())})", "ebay")
            except EOFError:
                return 0
            try:
                site = canonical_site_name(raw_site)
                break
            except ScraperError as exc:
                print(f"error: {exc}", file=sys.stderr)

    requires_location = site in ("facebook_marketplace", "craigslist")
    location = args.location
    if location is None:
        hint = {
            "facebook_marketplace": "Marketplace slug, e.g. toronto",
            "craigslist": "Craigslist region, e.g. sfbay",
        }.get(site, "postal code")
        suffix = "" if requires_location else ", optional"
        while True:
            try:
                location = _prompt_line(f"Location ({hint}{suffix})", None if requires_location else "")
            except EOFError:
                return 0
            if location or not requires_location:
                break
            print(f"A location is required for {site}.", file=sys.stderr)
    location = location or ""

    db = Database(args.db)
    processed = 0
    had_error = False
    try:
        while True:
            try:
                raw_items = input(
                    "Item name (comma-separated for multiple, blank to finish): "
                ).strip()
            except EOFError:
                break
            if not raw_items:
                break
            items = [part.strip() for part in raw_items.split(",") if part.strip()]
            if not items:
                continue
            for item in items:
                processed += 1
                try:
                    query_id = db.ensure_query(
                        site=site,
                        query=item,
                        location=location,
                        url="",
                        max_items=args.max_items,
                        max_pages=args.max_pages,
                    )
                    row = db.get_query(query_id)
                    if row is None:  # pragma: no cover - defensive
                        raise ScraperError(f"Saved query #{query_id} disappeared.")
                    outcome = _execute_query(
                        db,
                        row,
                        logger=logger,
                        http_settings=settings,
                        config_path=args.config,
                        session_dir=args.session_dir,
                    )
                except (ScraperError, sqlite3.Error) as exc:
                    had_error = True
                    print(f"\n[{item}] error: {exc}", file=sys.stderr)
                    continue
                _print_interactive_results(outcome, args.show_results)
    finally:
        db.close()
    if processed == 0:
        return 0
    return 1 if had_error else 0


def cmd_watch(args: argparse.Namespace) -> int:
    logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
    if args.iterations < 0:
        raise ValidationError("--iterations must be >= 0.")
    if args.interval < 0:
        raise ValidationError("--interval must be >= 0.")
    site_filter = canonical_site_name(args.site) if args.site else None
    settings = HttpSettings(
        impersonate=args.impersonate,
        proxy=args.proxy,
        save_session=True,
    )
    iterations: Optional[int]
    if args.once:
        iterations = 1
    elif args.iterations > 0:
        iterations = args.iterations
    else:
        iterations = None
    ids = list(dict.fromkeys(args.ids or []))

    db = Database(args.db)
    cycles = 0
    had_error = False
    try:
        while iterations is None or cycles < iterations:
            cycles += 1
            if ids:
                selected: list[dict[str, Any]] = []
                for query_id in ids:
                    row = db.get_query(query_id)
                    if row is None:
                        raise ValidationError(f"Query #{query_id} not found.")
                    selected.append(row)
            else:
                selected = db.list_queries(active_only=True, site=site_filter)
            if not selected:
                raise ValidationError(
                    "No saved active queries to watch. Add queries with "
                    "`webscraper queries add` or `webscraper scrape`, or pass query IDs."
                )
            for row in selected:
                try:
                    outcome = _execute_query(
                        db,
                        row,
                        logger=logger,
                        http_settings=settings,
                        config_path=args.config,
                        session_dir=args.session_dir,
                    )
                except (ScraperError, sqlite3.Error) as exc:
                    had_error = True
                    logger.error("Query #%s (%s) failed: %s", row.get("id"), row.get("site"), exc)
                    print(json.dumps(_error_summary(row, exc), ensure_ascii=False))
                    sys.stdout.flush()
                    continue
                print(json.dumps(_outcome_summary(outcome), ensure_ascii=False))
                sys.stdout.flush()
            if iterations is not None and cycles >= iterations:
                break
            logger.info("Watch cycle %d complete; sleeping %.1fs.", cycles, args.interval)
            _sleep(args.interval)
    finally:
        db.close()
    return 1 if had_error else 0


def cmd_queries(args: argparse.Namespace) -> int:
    action = getattr(args, "queries_command", None) or "list"
    db = Database(args.db)
    try:
        if action == "list":
            site_filter = canonical_site_name(args.site) if args.site else None
            rows = db.list_queries(active_only=bool(args.active), site=site_filter)
            if args.json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            elif not rows:
                print("No saved queries.")
            else:
                _print_table(
                    ["ID", "Active", "Site", "Query", "Location", "Max", "Listings", "Last status", "Last run"],
                    [
                        [
                            row["id"],
                            "yes" if row["active"] else "no",
                            row["site"],
                            _short(row["query"] or row["url"], 40),
                            row["location"],
                            row["max_items"],
                            row["listing_count"],
                            row["last_status"] or "",
                            row["last_run_at"] or "",
                        ]
                        for row in rows
                    ],
                )
            return 0

        if action == "add":
            site = canonical_site_name(args.site)
            adapter = create_scraper(
                site,
                config_path=args.config,
                session_dir=getattr(args, "session_dir", None),
            )
            request = ScrapeRequest(
                site=site,
                query=args.query,
                location=args.location,
                url=args.url,
                max_items=args.max_items,
                max_pages=args.max_pages,
            )
            adapter.resolve_start_url(request)
            query_id = db.ensure_query(
                site=site,
                query=args.query,
                location=args.location,
                url=args.url,
                max_items=args.max_items,
                max_pages=args.max_pages,
            )
            row = db.get_query(query_id)
            print(json.dumps(row, indent=2, ensure_ascii=False))
            return 0

        if action == "remove":
            if not db.remove_query(args.query_id):
                raise ValidationError(f"Query #{args.query_id} not found.")
            print(json.dumps({"removed": args.query_id}, indent=2))
            return 0

        if action in ("enable", "disable"):
            active = action == "enable"
            if not db.set_query_active(args.query_id, active):
                raise ValidationError(f"Query #{args.query_id} not found.")
            print(json.dumps({"query_id": args.query_id, "active": active}, indent=2))
            return 0

        if action == "run":
            logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
            if args.ids and args.all:
                raise ValidationError("Pass query IDs or --all, not both.")
            site_filter = canonical_site_name(args.site) if args.site else None
            ids = list(dict.fromkeys(args.ids or []))
            rows: list[dict[str, Any]] = []
            if ids:
                for query_id in ids:
                    row = db.get_query(query_id)
                    if row is None:
                        raise ValidationError(f"Query #{query_id} not found.")
                    rows.append(row)
            elif args.all:
                rows = db.list_queries(site=site_filter)
            else:
                rows = db.list_queries(active_only=True, site=site_filter)
            settings = HttpSettings(
                impersonate=args.impersonate,
                proxy=args.proxy,
                save_session=True,
            )
            summaries: list[dict[str, Any]] = []
            had_error = False
            for row in rows:
                try:
                    outcome = _execute_query(
                        db,
                        row,
                        logger=logger,
                        http_settings=settings,
                        config_path=args.config,
                        session_dir=args.session_dir,
                    )
                except (ScraperError, sqlite3.Error) as exc:
                    had_error = True
                    logger.error("Query #%s (%s) failed: %s", row.get("id"), row.get("site"), exc)
                    summaries.append(_error_summary(row, exc))
                    continue
                summaries.append(_outcome_summary(outcome))
            print(json.dumps(summaries, indent=2, ensure_ascii=False))
            return 1 if had_error else 0

        raise ValidationError(f"Unknown queries subcommand: {action!r}.")
    finally:
        db.close()


def cmd_items(args: argparse.Namespace) -> int:
    if args.limit < 1:
        raise ValidationError("--limit must be >= 1.")
    if args.offset < 0:
        raise ValidationError("--offset must be >= 0.")
    if args.min_price is not None and args.max_price is not None and args.min_price > args.max_price:
        raise ValidationError("--min-price cannot be greater than --max-price.")
    if args.json and (args.format or args.output):
        raise ValidationError("Use --json for stdout or --format/--output for files, not both.")
    site_filter = canonical_site_name(args.site) if args.site else None

    db = Database(args.db)
    try:
        rows = db.list_listings(
            site=site_filter,
            query_id=args.query_id,
            search=args.search,
            min_price=args.min_price,
            max_price=args.max_price,
            limit=args.limit,
            offset=args.offset,
        )
    finally:
        db.close()

    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0

    fmt = args.format
    output = args.output
    if output is not None or (fmt is not None and fmt != "json"):
        if output is None:
            raise ValidationError("--output is required when exporting CSV or JSONL.")
        fmt = fmt or "json"
        written = _write_listing_rows(rows, output, fmt)
        print(
            json.dumps(
                {"listings": len(rows), "format": fmt, "output": str(written)},
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if fmt == "json":
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0

    if not rows:
        print("No listings found.")
        return 0
    _print_table(
        ["ID", "Site", "Price", "Title", "Location", "Last seen", "URL"],
        [
            [
                row["id"],
                row["site"],
                _display_price(row.get("price"), row.get("currency"), row.get("price_raw") or ""),
                _short(row.get("title"), 50),
                _short(row.get("location"), 30),
                row.get("last_seen_at") or "",
                _short(row.get("url"), 70),
            ]
            for row in rows
        ],
    )
    return 0


def cmd_runs(args: argparse.Namespace) -> int:
    if args.limit < 1:
        raise ValidationError("--limit must be >= 1.")
    db = Database(args.db)
    try:
        runs = db.list_runs(limit=args.limit, query_id=args.query_id)
    finally:
        db.close()
    if args.json:
        print(json.dumps(runs, indent=2, ensure_ascii=False))
        return 0
    if not runs:
        print("No runs recorded.")
        return 0
    _print_table(
        ["ID", "Query ID", "Site", "Query", "Status", "Started", "Pages", "Found", "New", "Error"],
        [
            [
                run["id"],
                run["query_id"],
                run["site"],
                _short(run["query"] or run["url"], 35),
                run["status"],
                run["started_at"],
                run["pages_visited"],
                run["listings_found"],
                run["listings_new"],
                _short(run["error"], 50),
            ]
            for run in runs
        ],
    )
    return 0


def cmd_cookies(args: argparse.Namespace) -> int:
    action = args.cookies_command
    site = canonical_site_name(args.site)
    config = load_site_config(args.config) if args.config else load_builtin_config(site)
    adapter = create_scraper(site, config=config, session_dir=args.session_dir)
    if config.site != site:  # create_scraper already checks; kept for clarity
        raise ValidationError(
            f"Config site {config.site!r} does not match requested site {site!r}."
        )
    target = adapter.state_file_path()

    if action == "import":
        records, fmt = load_cookie_file(
            args.file, base_url=config.base_url, cookie_domain=args.domain
        )
        if not records:
            raise ValidationError(f"No cookies found in {args.file}.")
        save_session_file(target, records)
        print(
            json.dumps(
                {
                    "site": site,
                    "format": fmt,
                    "cookies": len(records),
                    "session_file": str(target),
                    "domains": sorted({record["domain"] for record in records if record.get("domain")}),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if action == "show":
        exists = target.is_file()
        records = load_session_file(target) if exists else []
        print(
            json.dumps(
                {
                    "site": site,
                    "session_file": str(target),
                    "exists": exists,
                    "cookies": [
                        {
                            "name": record.get("name"),
                            "domain": record.get("domain"),
                            "path": record.get("path"),
                            "expires": record.get("expires"),
                            "secure": bool(record.get("secure")),
                            "httpOnly": bool(record.get("httpOnly")),
                        }
                        for record in records
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if action == "clear":
        removed = target.is_file()
        if removed:
            try:
                target.unlink()
            except OSError as exc:
                raise ScraperError(f"Could not remove session file {target}: {exc}") from exc
        print(json.dumps({"site": site, "session_file": str(target), "removed": removed}, indent=2))
        return 0

    raise ValidationError(f"Unknown cookies subcommand: {action!r}.")


def cmd_ui(args: argparse.Namespace) -> int:
    logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
    db_path = Path(args.db).expanduser() if args.db else default_db_path()
    session_dir = getattr(args, "session_dir", None)
    url = f"http://{args.host}:{args.port}/"
    print(f"Web UI: {url} (database: {db_path})", flush=True)
    if getattr(args, "open_browser", False):
        try:
            webbrowser.open(url)
        except Exception as exc:  # pragma: no cover - depends on desktop environment
            logger.warning("Could not open browser for %s: %s", url, exc)
    serve_ui(
        db_path,
        host=args.host,
        port=args.port,
        session_dir=session_dir,
        logger=logger,
    )
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    if not hasattr(args, "open_browser"):
        args.open_browser = False
    if not hasattr(args, "session_dir"):
        args.session_dir = None
    return cmd_ui(args)


def cmd_sites(args: argparse.Namespace) -> int:
    sites = describe_sites()
    if args.json:
        print(json.dumps(sites, indent=2, ensure_ascii=False))
        return 0
    for info in sites:
        if info.get("error"):
            print(f"{info['site']}: CONFIG ERROR: {info['error']}")
            continue
        aliases = ", ".join(info.get("aliases") or []) or "-"
        login = "yes" if info.get("requires_login") else "no"
        print(
            f"{info['site']} ({info.get('display_name', '')}) | "
            f"aliases: {aliases} | login: {login} | "
            f"http: {info.get('impersonate') or '-'} | pagination: {info.get('strategy')}"
        )
    return 0


def cmd_parse(args: argparse.Namespace) -> int:
    logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
    site = canonical_site_name(args.site)
    if args.config:
        config = load_site_config(args.config)
        if config.site != site:
            raise ValidationError(
                f"Config site {config.site!r} does not match requested site {site!r}."
            )
    else:
        config = load_builtin_config(site)

    if args.html == "-":
        html = sys.stdin.read()
    else:
        html_path = Path(args.html)
        if not html_path.is_file():
            raise ValidationError(f"HTML file not found: {html_path}")
        html = html_path.read_text(encoding="utf-8", errors="replace")

    listings = parse_listings_from_html(
        html,
        config,
        args.base_url or config.base_url,
        max_items=args.max_items,
    )
    logger.info("Parsed %d listing(s) from %s.", len(listings), args.html)

    if args.output is None:
        if args.format != "json":
            raise ValidationError("--format csv/jsonl requires --output; stdout output is JSON only.")
        print(
            json.dumps(
                [listing.to_dict() for listing in listings],
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    written = write_listings(listings, args.output, args.format)
    print(json.dumps({"listings": len(listings), "output": str(written)}, indent=2))
    return 0


def cmd_validate_config(args: argparse.Namespace) -> int:
    config = load_site_config(args.path)
    summary = {
        "valid": True,
        "site": config.site,
        "display_name": config.display_name,
        "base_url": config.base_url,
        "card_selectors": list(config.card.selectors),
        "fields": sorted(config.card.fields),
        "pagination_strategy": config.pagination.strategy,
        "max_pages": config.pagination.max_pages,
        "requires_login": config.session.requires_login,
        "blockers": len(config.blockers),
        "default_currency": config.default_currency,
        "http": {
            "impersonate": config.http.impersonate,
            "timeout_s": config.http.timeout_s,
            "warmup_url": config.http.warmup_url,
        },
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except (ScraperError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
