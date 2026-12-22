"""Small read-only local dashboard for the SQLite database.

Runs entirely on the Python standard library web server.  The page refreshes
itself every few seconds and reads a fresh SQLite snapshot on each request, so
it updates while ``webscraper watch`` is writing listings into the database.
"""

from __future__ import annotations

import html
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from .db import Database

REFRESH_SECONDS = 5
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def _e(value: Any) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _money(row: dict[str, Any]) -> str:
    price = row.get("price")
    if price is None:
        return ""
    raw = f"{price:.2f}".rstrip("0").rstrip(".") if isinstance(price, float) else str(price)
    currency = row.get("currency")
    return f"{currency} {raw}" if currency else raw


def _safe_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _render_rows_listings(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return '<tr><td colspan="7" class="empty">No listings yet. Run a scrape or watch query.</td></tr>'
    parts: list[str] = []
    for row in rows:
        url = row.get("url") or ""
        link = (
            f'<a href="{_e(url)}" target="_blank" rel="noopener noreferrer">{_e(url)}</a>'
            if url
            else ""
        )
        parts.append(
            "<tr>"
            f'<td>{_e(row.get("id"))}</td>'
            f'<td>{_e(row.get("site"))}</td>'
            f'<td class="price">{_e(_money(row))}</td>'
            f'<td>{_e(row.get("title"))}</td>'
            f'<td>{_e(row.get("location"))}</td>'
            f'<td class="url">{link}</td>'
            f'<td>{_e(row.get("last_seen_at"))}</td>'
            "</tr>"
        )
    return "".join(parts)


def _render_rows_queries(queries: list[dict[str, Any]]) -> str:
    if not queries:
        return '<tr><td colspan="8" class="empty">No saved queries yet.</td></tr>'
    parts: list[str] = []
    for query in queries:
        label = query.get("query") or query.get("url") or ""
        parts.append(
            "<tr>"
            f'<td>{_e(query.get("id"))}</td>'
            f'<td>{_e(query.get("site"))}</td>'
            f'<td>{_e(label)}</td>'
            f'<td>{_e(query.get("location"))}</td>'
            f'<td>{"yes" if query.get("active") else "no"}</td>'
            f'<td>{_e(query.get("listing_count", 0))}</td>'
            f'<td>{_e(query.get("last_status") or "")}</td>'
            f'<td>{_e(query.get("last_run_at") or "")}</td>'
            "</tr>"
        )
    return "".join(parts)


def _render_rows_runs(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return '<tr><td colspan="8" class="empty">No runs yet.</td></tr>'
    parts: list[str] = []
    for run in runs:
        parts.append(
            "<tr>"
            f'<td>{_e(run.get("id"))}</td>'
            f'<td>{_e(run.get("query_id"))}</td>'
            f'<td>{_e(run.get("site"))}</td>'
            f'<td>{_e(run.get("query") or run.get("url"))}</td>'
            f'<td>{_e(run.get("status"))}</td>'
            f'<td>{_e(run.get("listings_new", 0))} new / {_e(run.get("listings_found", 0))} found</td>'
            f'<td>{_e(run.get("pages_visited", 0))}</td>'
            f'<td class="url">{_e(run.get("error") or "")}</td>'
            "</tr>"
        )
    return "".join(parts)


def render_dashboard_html(
    db: Database,
    *,
    search: Optional[str] = None,
    site: Optional[str] = None,
    query_id: Optional[int] = None,
    limit: int = 200,
    refresh_seconds: int = REFRESH_SECONDS,
) -> str:
    stats = db.stats()
    queries = db.list_queries()
    runs = db.list_runs(limit=10)
    listings = db.list_listings(
        site=site or None,
        query_id=query_id,
        search=search or None,
        limit=limit,
    )
    matched = db.count_listings(site=site or None, query_id=query_id, search=search or None)
    last_run = stats.get("last_run") or {}

    site_options = ['<option value="">All sites</option>'] + [
        f'<option value="{_e(name)}"{" selected" if name == site else ""}>{_e(name)}</option>'
        for name in sorted({q["site"] for q in queries})
    ]
    query_options = ['<option value="">All queries</option>'] + [
        f'<option value="{_e(q["id"])}"{" selected" if query_id == q["id"] else ""}>'
        f'#{_e(q["id"])} {_e(q["site"])}: {_e(q["query"] or q["url"])}</option>'
        for q in queries
    ]
    last_run_text = ""
    if last_run:
        last_run_text = (
            f'Last run: #{_e(last_run.get("id"))} {_e(last_run.get("site"))} '
            f'({_e(last_run.get("status"))}, {_e(last_run.get("finished_at") or "running")})'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="{int(refresh_seconds)}">
<title>Web Scraper Dashboard</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; margin: 0; padding: 24px; background: #111418; color: #e8edf2; }}
  h1 {{ margin: 0 0 4px; font-size: 24px; }}
  h2 {{ margin: 28px 0 10px; font-size: 18px; }}
  .muted {{ color: #9aa7b4; font-size: 13px; }}
  .cards {{ display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0; }}
  .card {{ background: #1b2129; border: 1px solid #2a3440; border-radius: 8px; padding: 12px 16px; min-width: 120px; }}
  .card .n {{ font-size: 22px; font-weight: 650; }}
  .card .l {{ color: #9aa7b4; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }}
  form {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 14px 0; align-items: center; }}
  input, select, button {{ background: #1b2129; color: #e8edf2; border: 1px solid #334150; border-radius: 6px; padding: 7px 9px; font-size: 14px; }}
  button {{ cursor: pointer; }}
  a {{ color: #7cc4ff; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
  th, td {{ border-bottom: 1px solid #2a3440; padding: 7px 8px; text-align: left; vertical-align: top; }}
  th {{ color: #9aa7b4; font-weight: 600; position: sticky; top: 0; background: #111418; }}
  td.price {{ white-space: nowrap; }}
  td.url {{ max-width: 380px; overflow-wrap: anywhere; }}
  .empty {{ color: #9aa7b4; text-align: center; padding: 18px; }}
  .wrap {{ overflow-x: auto; }}
</style>
</head>
<body>
<h1>Web Scraper Dashboard</h1>
<div class="muted">Database: {_e(stats.get("database"))} &middot; auto-refresh every {int(refresh_seconds)}s &middot; {_e(last_run_text)}</div>
<div class="cards">
  <div class="card"><div class="n">{_e(stats.get("active_queries"))}/{_e(stats.get("queries"))}</div><div class="l">Active queries</div></div>
  <div class="card"><div class="n">{_e(stats.get("listings"))}</div><div class="l">Listings stored</div></div>
  <div class="card"><div class="n">{_e(stats.get("runs"))}</div><div class="l">Runs</div></div>
  <div class="card"><div class="n">{_e(matched)}</div><div class="l">Matching filter</div></div>
</div>

<form method="get" action="/">
  <input type="text" name="search" placeholder="Search title, location, price..." value="{_e(search or "")}">
  <select name="site">{''.join(site_options)}</select>
  <select name="query_id">{''.join(query_options)}</select>
  <input type="number" name="limit" min="1" max="1000" value="{int(limit)}" style="width:90px">
  <button type="submit">Filter</button>
  <a href="/">Reset</a>
</form>

<h2>Listings ({len(listings)} shown / {matched} matched)</h2>
<div class="wrap">
<table>
<thead><tr><th>ID</th><th>Site</th><th>Price</th><th>Title</th><th>Location</th><th>URL</th><th>Last seen</th></tr></thead>
<tbody>{_render_rows_listings(listings)}</tbody>
</table>
</div>

<h2>Saved queries</h2>
<div class="wrap">
<table>
<thead><tr><th>ID</th><th>Site</th><th>Query</th><th>Location</th><th>Active</th><th>Listings</th><th>Last status</th><th>Last run</th></tr></thead>
<tbody>{_render_rows_queries(queries)}</tbody>
</table>
</div>

<h2>Recent runs</h2>
<div class="wrap">
<table>
<thead><tr><th>ID</th><th>Query ID</th><th>Site</th><th>Query</th><th>Status</th><th>Results</th><th>Pages</th><th>Error</th></tr></thead>
<tbody>{_render_rows_runs(runs)}</tbody>
</table>
</div>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "WebScraperDashboard/2.0"
    db_path: Path = Path("data/webscraper.db")
    logger = logging.getLogger("webscraper.dashboard")

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlsplit(self.path)
        params = parse_qs(parsed.query)
        search = (params.get("search") or [""])[0]
        site = (params.get("site") or [""])[0]
        query_id = _safe_int((params.get("query_id") or [""])[0])
        limit = _safe_int((params.get("limit") or ["200"])[0]) or 200
        limit = max(1, min(limit, 1000))

        try:
            with Database(self.db_path) as db:
                if parsed.path == "/api/listings":
                    payload = {
                        "stats": db.stats(),
                        "queries": db.list_queries(),
                        "listings": db.list_listings(
                            site=site or None,
                            query_id=query_id,
                            search=search or None,
                            limit=limit,
                        ),
                    }
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self._send(200, "application/json; charset=utf-8", body)
                    return
                if parsed.path in ("/", "/index.html"):
                    html_text = render_dashboard_html(
                        db,
                        search=search or None,
                        site=site or None,
                        query_id=query_id,
                        limit=limit,
                    )
                    self._send(200, "text/html; charset=utf-8", html_text.encode("utf-8"))
                    return
                self._send(404, "text/plain; charset=utf-8", b"Not found")
        except Exception as exc:  # pragma: no cover - defensive server boundary
            self.logger.exception("Dashboard request failed")
            self._send(500, "text/plain; charset=utf-8", f"Dashboard error: {exc}".encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        self.logger.debug("%s - %s", self.address_string(), format % args)


def make_server(
    db_path: str | Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    logger: Optional[logging.Logger] = None,
) -> ThreadingHTTPServer:
    resolved = Path(db_path).expanduser()
    handler_cls = type(
        "BoundDashboardHandler",
        (DashboardHandler,),
        {"db_path": resolved, "logger": logger or logging.getLogger("webscraper.dashboard")},
    )
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.daemon_threads = True
    return server


def serve_dashboard(
    db_path: str | Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    logger: Optional[logging.Logger] = None,
) -> None:
    server = make_server(db_path, host=host, port=port, logger=logger)
    log = logger or logging.getLogger("webscraper.dashboard")
    log.info("Dashboard listening on http://%s:%s/ (database: %s)", host, port, db_path)
    try:
        server.serve_forever()
    finally:
        server.server_close()
