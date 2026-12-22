"""Command-line interface for the scraper."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from . import __version__
from .browser import BrowserSettings
from .config import load_builtin_config, load_site_config
from .exceptions import ScraperError, ValidationError
from .exporters import FORMATS, export_result, write_listings
from .logging_utils import setup_logging
from .models import ScrapeRequest
from .parser import parse_listings_from_html
from .sites.registry import (
    available_site_keys,
    canonical_site_name,
    create_scraper,
    describe_sites,
)


def _add_logging_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    group.add_argument(
        "--quiet",
        action="store_true",
        help="Only log errors.",
    )


def _build_scrape_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "scrape",
        help="Scrape listings from a site.",
        description=(
            "Scrape listings and export them as JSON/JSONL/CSV. "
            f"Sites/aliases: {', '.join(available_site_keys())}."
        ),
    )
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
        help="Override the site's page/scroll-round limit.",
    )
    parser.add_argument(
        "-f",
        "--format",
        nargs="+",
        choices=list(FORMATS),
        default=["json"],
        help="Output format(s): json, csv, jsonl (default: json).",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        default="outputs",
        help="Directory for exported files (default: outputs).",
    )
    parser.add_argument("--config", help="Path to a custom site YAML config.")
    parser.add_argument(
        "--session-dir",
        help="Directory for session/cookie files (overrides the config's state_file path).",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run the browser with a visible window.",
    )
    parser.add_argument(
        "--slow-mo-ms",
        type=int,
        default=0,
        help="Slow down Playwright actions by this many milliseconds.",
    )
    parser.add_argument(
        "--no-save-session",
        action="store_true",
        help="Do not write the browser session back to disk after scraping.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the request, print the resolved start URL and exit without launching a browser.",
    )
    _add_logging_flags(parser)
    parser.set_defaults(func=cmd_scrape)


def _build_login_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "login",
        help="Open a headed browser to log in and save the session.",
    )
    parser.add_argument("site", help="Site name or alias (e.g. facebook).")
    parser.add_argument("--config", help="Path to a custom site YAML config.")
    parser.add_argument(
        "--session-dir",
        help="Directory for the saved session file.",
    )
    _add_logging_flags(parser)
    parser.set_defaults(func=cmd_login)


def _build_sites_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("sites", help="List supported sites and their config summary.")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    parser.set_defaults(func=cmd_sites)


def _build_parse_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "parse",
        help="Parse a saved HTML file offline with a site's selectors (no browser).",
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
        description="Config-driven scraper for marketplaces and classifieds sites.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command")
    _build_scrape_parser(subparsers)
    _build_login_parser(subparsers)
    _build_sites_parser(subparsers)
    _build_parse_parser(subparsers)
    _build_validate_parser(subparsers)
    return parser


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_scrape(args: argparse.Namespace) -> int:
    logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
    site = canonical_site_name(args.site)
    settings = BrowserSettings(
        headless=not args.headed,
        slow_mo_ms=max(0, int(args.slow_mo_ms)),
        save_session=not args.no_save_session,
    )
    adapter = create_scraper(
        site,
        config_path=args.config,
        browser_settings=settings,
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

    if args.dry_run:
        start_url = adapter.resolve_start_url(request)
        payload = {
            "site": site,
            "start_url": start_url,
            "pagination_strategy": adapter.config.pagination.strategy,
            "requires_login": adapter.config.session.requires_login,
            "session_file": str(adapter.state_file_path()),
            "max_items": request.max_items,
            "max_pages": adapter.effective_max_pages(request),
            "dry_run": True,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    result = adapter.scrape(request)
    written = export_result(result, args.format, args.output_dir)
    summary = {
        "site": result.site,
        "listings": len(result.listings),
        "pages_visited": result.pages_visited,
        "duration_seconds": round(result.duration_seconds, 2),
        "outputs": [str(path) for path in written],
        "warnings": result.warnings,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    logger = setup_logging(verbose=args.verbose, quiet=args.quiet)
    site = canonical_site_name(args.site)
    settings = BrowserSettings(headless=False)
    adapter = create_scraper(
        site,
        config_path=args.config,
        browser_settings=settings,
        logger=logger,
        session_dir=args.session_dir,
    )

    def prompt(target: Path) -> None:
        print(
            f"Log in to {adapter.config.display_name} in the browser window "
            f"({adapter.config.session.login_url}), then press Enter here to save "
            f"the session to {target}.",
            file=sys.stderr,
        )
        try:
            input()
        except EOFError as exc:
            raise ScraperError(
                "Interactive login requires a terminal to confirm the session was saved."
            ) from exc

    path = adapter.login(prompt=prompt)
    print(json.dumps({"site": site, "session_file": str(path)}, indent=2))
    return 0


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
            f"aliases: {aliases} | login: {login} | pagination: {info.get('strategy')}"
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
        "card_selectors": list(config.card.selectors),
        "fields": sorted(config.card.fields),
        "pagination_strategy": config.pagination.strategy,
        "max_pages": config.pagination.max_pages,
        "requires_login": config.session.requires_login,
        "blockers": len(config.blockers),
        "default_currency": config.default_currency,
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
    except ScraperError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
