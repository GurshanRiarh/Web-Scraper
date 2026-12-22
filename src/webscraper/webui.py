"""Interactive local web UI for scraping and browsing stored listings."""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import sqlite3
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .cookies import (
    default_domain_for_base_url,
    load_session_file,
    parse_cookie_text,
    save_session_file,
)
from .db import DB_EXPORT_FIELDS, Database
from .exceptions import ScraperError, ValidationError
from .http_client import HttpSettings
from .models import ScrapeRequest
from .sites.registry import canonical_site_name, describe_sites

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
REFRESH_SECONDS = 5
UI_REQUEST_HEADER = "X-Requested-With"
UI_REQUEST_VALUE = "webscraper-ui"
MAX_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_LISTINGS_LIMIT = 25
MAX_LISTINGS_LIMIT = 500
DEFAULT_RUNS_LIMIT = 50
MAX_RUNS_LIMIT = 200
EXPORT_FORMATS = ("csv", "json", "jsonl")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "img-src 'self' data: https: http:; "
        "style-src 'self'; "
        "script-src 'self'; "
        "connect-src 'self'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}

_QUERY_ACTION_RE = re.compile(r"^/api/queries/(\d+)/(run|enable|disable)$")
_QUERY_ITEM_RE = re.compile(r"^/api/queries/(\d+)$")


class _HTTPError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _safe_int(value: Any) -> Optional[int]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _text_field(body: dict[str, Any], key: str) -> str:
    value = body.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"Field '{key}' must be a string.")
    return value.strip()


def _positive_int(
    value: Any, name: str, *, default: Optional[int] = None
) -> Optional[int]:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValidationError(f"{name} must be an integer.")
    if isinstance(value, float) and not value.is_integer():
        raise ValidationError(f"{name} must be an integer.")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} must be an integer.") from exc
    if number < 1:
        raise ValidationError(f"{name} must be >= 1.")
    return number


def _coerce_bool(value: Any, *, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    raise ValidationError("Boolean field must be true or false.")


def _first(params: dict[str, list[str]], key: str) -> str:
    values = params.get(key) or [""]
    return values[0].strip()


def _price_param(params: dict[str, list[str]], key: str) -> Optional[float]:
    raw = _first(params, key)
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValidationError(f"'{key}' must be a number.") from exc
    if not math.isfinite(value):
        raise ValidationError(f"'{key}' must be a finite number.")
    return value


def _query_payload(body: dict[str, Any]) -> dict[str, Any]:
    site_raw = _text_field(body, "site")
    if not site_raw:
        raise ValidationError("Site is required.")
    site = canonical_site_name(site_raw)
    return {
        "site": site,
        "query": _text_field(body, "query"),
        "location": _text_field(body, "location"),
        "url": _text_field(body, "url"),
        "max_items": _positive_int(body.get("max_items"), "max_items", default=50),
        "max_pages": _positive_int(body.get("max_pages"), "max_pages"),
    }


def _http_settings(body: dict[str, Any]) -> HttpSettings:
    return HttpSettings(
        impersonate=_text_field(body, "impersonate") or None,
        proxy=_text_field(body, "proxy") or None,
        save_session=_coerce_bool(body.get("save_session"), default=True),
    )


def _listing_filters(params: dict[str, list[str]]) -> dict[str, Any]:
    site_raw = _first(params, "site")
    site = canonical_site_name(site_raw) if site_raw else None
    query_id = _safe_int(_first(params, "query_id"))
    search = _first(params, "search") or None
    min_price = _price_param(params, "min_price")
    max_price = _price_param(params, "max_price")
    if min_price is not None and max_price is not None and min_price > max_price:
        raise ValidationError("Minimum price cannot be greater than maximum price.")
    return {
        "site": site,
        "query_id": query_id,
        "search": search,
        "min_price": min_price,
        "max_price": max_price,
    }


def _listing_page_params(
    params: dict[str, list[str]]
) -> tuple[dict[str, Any], int, int]:
    filters = _listing_filters(params)
    raw_limit = _first(params, "limit")
    limit = _safe_int(raw_limit) if raw_limit else None
    if limit is None:
        limit = DEFAULT_LISTINGS_LIMIT
    limit = max(1, min(limit, MAX_LISTINGS_LIMIT))
    raw_offset = _first(params, "offset")
    offset = _safe_int(raw_offset) if raw_offset else 0
    if offset is None or offset < 0:
        offset = 0
    return filters, limit, offset


def _mtime_iso(path: Path) -> Optional[str]:
    try:
        timestamp = path.stat().st_mtime
    except OSError:
        return None
    return (
        datetime.fromtimestamp(timestamp, tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _overview_payload(db_path: Path) -> dict[str, Any]:
    with Database(db_path) as db:
        stats = db.stats()
        queries = db.list_queries()
        recent_runs = db.list_runs(limit=5)
        recent_listings = db.list_listings(limit=5)
    return {
        "stats": stats,
        "last_run": stats.get("last_run"),
        "active_queries": [query for query in queries if query.get("active")],
        "recent_runs": recent_runs,
        "recent_listings": recent_listings,
        "sites": describe_sites(),
    }


def _listings_payload(
    db_path: Path, filters: dict[str, Any], limit: int, offset: int
) -> dict[str, Any]:
    with Database(db_path) as db:
        stats = db.stats()
        queries = db.list_queries()
        listings = db.list_listings(**filters, limit=limit, offset=offset)
        total = db.count_listings(**filters)
    return {
        "stats": stats,
        "queries": queries,
        "listings": listings,
        "total": total,
        "limit": limit,
        "offset": offset,
        "filters": filters,
    }


def _runs_payload(db_path: Path, params: dict[str, list[str]]) -> dict[str, Any]:
    raw_limit = _first(params, "limit")
    limit = _safe_int(raw_limit) if raw_limit else None
    if limit is None:
        limit = DEFAULT_RUNS_LIMIT
    limit = max(1, min(limit, MAX_RUNS_LIMIT))
    query_id = _safe_int(_first(params, "query_id"))
    with Database(db_path) as db:
        runs = db.list_runs(limit=limit, query_id=query_id)
    return {"runs": runs, "limit": limit, "query_id": query_id}


def _queries_payload(db_path: Path) -> dict[str, Any]:
    with Database(db_path) as db:
        return {"queries": db.list_queries()}


def _validate_query_request(
    payload: dict[str, Any],
    *,
    session_dir: Optional[Path],
    http_settings: Optional[HttpSettings] = None,
    logger: Optional[logging.Logger] = None,
) -> tuple[Any, ScrapeRequest]:
    from . import cli as cli_module

    adapter = cli_module.create_scraper(
        payload["site"],
        http_settings=http_settings,
        logger=logger,
        session_dir=session_dir,
    )
    request = ScrapeRequest(
        site=payload["site"],
        query=payload["query"] or None,
        location=payload["location"] or None,
        url=payload["url"] or None,
        max_items=int(payload["max_items"]),
        max_pages=payload["max_pages"],
    )
    adapter.resolve_start_url(request)
    return adapter, request


def _create_query(
    db_path: Path,
    body: dict[str, Any],
    *,
    session_dir: Optional[Path],
    logger: logging.Logger,
) -> dict[str, Any]:
    payload = _query_payload(body)
    _validate_query_request(payload, session_dir=session_dir, logger=logger)
    with Database(db_path) as db:
        query_id = db.ensure_query(
            site=payload["site"],
            query=payload["query"],
            location=payload["location"],
            url=payload["url"],
            max_items=payload["max_items"],
            max_pages=payload["max_pages"],
        )
        row = db.get_query(query_id)
    if row is None:
        raise ScraperError(f"Saved query #{query_id} disappeared.")
    return row


def _perform_scrape(
    db_path: Path,
    body: dict[str, Any],
    *,
    session_dir: Optional[Path],
    logger: logging.Logger,
) -> dict[str, Any]:
    from . import cli as cli_module

    payload = _query_payload(body)
    settings = _http_settings(body)
    adapter, _request = _validate_query_request(
        payload,
        session_dir=session_dir,
        http_settings=settings,
        logger=logger,
    )
    with Database(db_path) as db:
        query_id = db.ensure_query(
            site=payload["site"],
            query=payload["query"],
            location=payload["location"],
            url=payload["url"],
            max_items=payload["max_items"],
            max_pages=payload["max_pages"],
        )
        row = db.get_query(query_id)
        if row is None:
            raise ScraperError(f"Saved query #{query_id} disappeared.")
        outcome = cli_module._execute_query(
            db,
            row,
            logger=logger,
            http_settings=settings,
            config_path=None,
            session_dir=session_dir,
            adapter=adapter,
        )
        summary = cli_module._outcome_summary(outcome)
        summary["database"] = str(db.path)
    return summary


def _run_query(
    db_path: Path,
    query_id: int,
    body: dict[str, Any],
    *,
    session_dir: Optional[Path],
    logger: logging.Logger,
) -> dict[str, Any]:
    from . import cli as cli_module

    settings = _http_settings(body)
    with Database(db_path) as db:
        row = db.get_query(query_id)
        if row is None:
            raise _HTTPError(404, f"Query #{query_id} not found.")
        outcome = cli_module._execute_query(
            db,
            row,
            logger=logger,
            http_settings=settings,
            config_path=None,
            session_dir=session_dir,
        )
        return cli_module._outcome_summary(outcome)


def _run_active_queries(
    db_path: Path,
    body: dict[str, Any],
    *,
    session_dir: Optional[Path],
    logger: logging.Logger,
) -> dict[str, Any]:
    from . import cli as cli_module

    settings = _http_settings(body)
    summaries: list[dict[str, Any]] = []
    with Database(db_path) as db:
        rows = db.list_queries(active_only=True)
        for row in rows:
            try:
                outcome = cli_module._execute_query(
                    db,
                    row,
                    logger=logger,
                    http_settings=settings,
                    config_path=None,
                    session_dir=session_dir,
                )
            except (ScraperError, sqlite3.Error) as exc:
                logger.error(
                    "Query #%s (%s) failed: %s", row.get("id"), row.get("site"), exc
                )
                summaries.append(cli_module._error_summary(row, exc))
                continue
            summaries.append(cli_module._outcome_summary(outcome))
    return {"summaries": summaries}


def _session_metadata(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": record.get("name"),
        "domain": record.get("domain"),
        "path": record.get("path"),
        "expires": record.get("expires"),
        "secure": bool(record.get("secure")),
        "httpOnly": bool(record.get("httpOnly")),
        "sameSite": record.get("sameSite"),
    }


def _sessions_payload(
    session_dir: Optional[Path], logger: logging.Logger
) -> dict[str, Any]:
    from . import cli as cli_module

    sessions: list[dict[str, Any]] = []
    for info in describe_sites():
        site = info["site"]
        entry: dict[str, Any] = {
            "site": site,
            "display_name": info.get("display_name") or site,
            "session_file": None,
            "exists": False,
            "cookies": [],
            "saved_at": None,
            "updated_at": None,
            "error": None,
        }
        try:
            adapter = cli_module.create_scraper(
                site, logger=logger, session_dir=session_dir
            )
            target = adapter.state_file_path()
            entry["session_file"] = str(target)
            if target.is_file():
                entry["exists"] = True
                entry["updated_at"] = _mtime_iso(target)
                try:
                    raw = json.loads(target.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        saved_at = raw.get("saved_at")
                        if isinstance(saved_at, str):
                            entry["saved_at"] = saved_at
                except (OSError, json.JSONDecodeError):
                    pass
                records = load_session_file(target)
                entry["cookies"] = [_session_metadata(record) for record in records]
        except Exception as exc:
            entry["error"] = str(exc)
        sessions.append(entry)
    return {
        "sessions": sessions,
        "session_dir": str(session_dir) if session_dir is not None else None,
    }


def _import_cookies(
    body: dict[str, Any],
    *,
    session_dir: Optional[Path],
    logger: logging.Logger,
) -> dict[str, Any]:
    from . import cli as cli_module

    site_raw = _text_field(body, "site")
    if not site_raw:
        raise ValidationError("Site is required.")
    site = canonical_site_name(site_raw)
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValidationError("Cookie data is required.")
    domain = _text_field(body, "domain") or None

    adapter = cli_module.create_scraper(site, logger=logger, session_dir=session_dir)
    config = adapter.config
    default_domain = domain or default_domain_for_base_url(config.base_url)
    records, fmt = parse_cookie_text(
        text, default_domain=default_domain, cookie_domain=domain
    )
    if not records:
        raise ValidationError("No cookies found in the supplied data.")
    target = adapter.state_file_path()
    save_session_file(target, records)
    return {
        "site": site,
        "format": fmt,
        "cookies": len(records),
        "session_file": str(target),
        "domains": sorted(
            {str(record.get("domain")) for record in records if record.get("domain")}
        ),
    }


def _clear_cookies(
    body: dict[str, Any],
    *,
    session_dir: Optional[Path],
    logger: logging.Logger,
) -> dict[str, Any]:
    from . import cli as cli_module

    site_raw = _text_field(body, "site")
    if not site_raw:
        raise ValidationError("Site is required.")
    site = canonical_site_name(site_raw)
    adapter = cli_module.create_scraper(site, logger=logger, session_dir=session_dir)
    target = adapter.state_file_path()
    removed = target.is_file()
    if removed:
        try:
            target.unlink()
        except OSError as exc:
            raise ScraperError(
                f"Could not remove session file {target}: {exc}"
            ) from exc
    return {"site": site, "session_file": str(target), "removed": removed}


def _export_listing_rows(db_path: Path, filters: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    offset = 0
    page_size = 1000
    with Database(db_path) as db:
        while True:
            batch = db.list_listings(**filters, limit=page_size, offset=offset)
            rows.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
    return rows


def _export_bytes(rows: list[dict[str, Any]], fmt: str) -> bytes:
    if fmt == "csv":
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(
            buffer, fieldnames=list(DB_EXPORT_FIELDS), lineterminator="\n"
        )
        writer.writeheader()
        for row in rows:
            out = {field: row.get(field) for field in DB_EXPORT_FIELDS}
            out["extra"] = json.dumps(
                row.get("extra") or {}, ensure_ascii=False, sort_keys=True
            )
            writer.writerow(
                {key: ("" if value is None else value) for key, value in out.items()}
            )
        return buffer.getvalue().encode("utf-8")
    if fmt == "json":
        payload = [
            {field: row.get(field) for field in DB_EXPORT_FIELDS} for row in rows
        ]
        return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if fmt == "jsonl":
        lines = [
            json.dumps(
                {field: row.get(field) for field in DB_EXPORT_FIELDS},
                ensure_ascii=False,
            )
            for row in rows
        ]
        return ("".join(line + "\n" for line in lines)).encode("utf-8")
    raise ValidationError(f"Unsupported export format: {fmt!r}.")


class UIHandler(BaseHTTPRequestHandler):
    server_version = f"WebScraperUI/{__version__}"
    db_path: Path = Path("data/webscraper.db")
    session_dir: Optional[Path] = None
    logger = logging.getLogger("webscraper.webui")

    def _send(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body)

    def _send_api_error(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _require_ui_header(self) -> bool:
        if (self.headers.get(UI_REQUEST_HEADER) or "").strip() != UI_REQUEST_VALUE:
            self._send_api_error(
                403, f"Missing or invalid {UI_REQUEST_HEADER} header."
            )
            return False
        return True

    def _require_json_content_type(self) -> bool:
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if content_type.strip().lower() != "application/json":
            self._send_api_error(415, "Content-Type must be application/json.")
            return False
        return True

    def _read_json_body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise _HTTPError(411, "Content-Length header is required.")
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise _HTTPError(400, "Invalid Content-Length header.") from exc
        if length < 0:
            raise _HTTPError(400, "Invalid Content-Length header.")
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            raise _HTTPError(413, "Request body is too large.")
        raw = self.rfile.read(length) if length else b""
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _HTTPError(400, "Request body must be valid JSON.") from exc
        if not isinstance(data, dict):
            raise _HTTPError(400, "Request body must be a JSON object.")
        return data

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        params = parse_qs(parsed.query, keep_blank_values=True)
        try:
            if path in ("/", "/index.html"):
                self._send(
                    200,
                    "text/html; charset=utf-8",
                    render_ui_html().encode("utf-8"),
                )
                return
            if path == "/app.css":
                self._send(200, "text/css; charset=utf-8", APP_CSS.encode("utf-8"))
                return
            if path == "/app.js":
                self._send(
                    200,
                    "text/javascript; charset=utf-8",
                    APP_JS.encode("utf-8"),
                )
                return
            if path == "/favicon.ico":
                self._send(204, "image/x-icon", b"")
                return
            if path == "/api/overview":
                self._send_json(200, _overview_payload(self.db_path))
                return
            if path == "/api/listings":
                filters, limit, offset = _listing_page_params(params)
                self._send_json(
                    200, _listings_payload(self.db_path, filters, limit, offset)
                )
                return
            if path == "/api/listings/export":
                self._handle_export(params)
                return
            if path == "/api/runs":
                self._send_json(200, _runs_payload(self.db_path, params))
                return
            if path == "/api/queries":
                self._send_json(200, _queries_payload(self.db_path))
                return
            if path == "/api/sites":
                self._send_json(200, {"sites": describe_sites()})
                return
            if path == "/api/sessions":
                self._send_json(
                    200, _sessions_payload(self.session_dir, self.logger)
                )
                return
            if path.startswith("/api/"):
                self._send_api_error(404, "Not found.")
                return
            self._send(404, "text/plain; charset=utf-8", b"Not found")
        except _HTTPError as exc:
            self._send_api_error(exc.status, exc.message)
        except (ScraperError, sqlite3.Error) as exc:
            self._send_api_error(400, str(exc))
        except Exception:
            self.logger.exception("Web UI GET request failed")
            if path.startswith("/api/"):
                self._send_api_error(500, "Internal server error.")
            else:
                self._send(500, "text/plain; charset=utf-8", b"Internal server error")

    def _handle_export(self, params: dict[str, list[str]]) -> None:
        fmt = _first(params, "format").lower() or "json"
        if fmt not in EXPORT_FORMATS:
            raise ValidationError("Export format must be one of: csv, json, jsonl.")
        filters = _listing_filters(params)
        rows = _export_listing_rows(self.db_path, filters)
        body = _export_bytes(rows, fmt)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        filename = f"webscraper-listings-{timestamp}.{fmt}"
        content_types = {
            "csv": "text/csv; charset=utf-8",
            "json": "application/json; charset=utf-8",
            "jsonl": "application/x-ndjson; charset=utf-8",
        }
        self._send(
            200,
            content_types[fmt],
            body,
            extra_headers={
                "Content-Disposition": f'attachment; filename="{filename}"'
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_ui_header():
            return
        if not self._require_json_content_type():
            return
        path = urlsplit(self.path).path
        try:
            body = self._read_json_body()
            self._dispatch_post(path, body)
        except _HTTPError as exc:
            self._send_api_error(exc.status, exc.message)
        except (ScraperError, sqlite3.Error) as exc:
            self._send_api_error(400, str(exc))
        except Exception:
            self.logger.exception("Web UI POST request failed")
            self._send_api_error(500, "Internal server error.")

    def _dispatch_post(self, path: str, body: dict[str, Any]) -> None:
        if path == "/api/scrape":
            summary = _perform_scrape(
                self.db_path,
                body,
                session_dir=self.session_dir,
                logger=self.logger,
            )
            self._send_json(200, {"summary": summary})
            return
        if path == "/api/queries":
            row = _create_query(
                self.db_path,
                body,
                session_dir=self.session_dir,
                logger=self.logger,
            )
            self._send_json(200, {"query": row})
            return
        if path == "/api/queries/run-active":
            payload = _run_active_queries(
                self.db_path,
                body,
                session_dir=self.session_dir,
                logger=self.logger,
            )
            self._send_json(200, payload)
            return
        if path == "/api/cookies/import":
            payload = _import_cookies(
                body, session_dir=self.session_dir, logger=self.logger
            )
            self._send_json(200, payload)
            return
        if path == "/api/cookies/clear":
            payload = _clear_cookies(
                body, session_dir=self.session_dir, logger=self.logger
            )
            self._send_json(200, payload)
            return

        action_match = _QUERY_ACTION_RE.match(path)
        if action_match:
            query_id = int(action_match.group(1))
            action = action_match.group(2)
            if action == "run":
                summary = _run_query(
                    self.db_path,
                    query_id,
                    body,
                    session_dir=self.session_dir,
                    logger=self.logger,
                )
                self._send_json(200, {"summary": summary})
                return
            active = action == "enable"
            with Database(self.db_path) as db:
                changed = db.set_query_active(query_id, active)
            if not changed:
                raise _HTTPError(404, f"Query #{query_id} not found.")
            self._send_json(200, {"query_id": query_id, "active": active})
            return

        raise _HTTPError(404, "Not found.")

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._require_ui_header():
            return
        path = urlsplit(self.path).path
        match = _QUERY_ITEM_RE.match(path)
        try:
            if not match:
                raise _HTTPError(404, "Not found.")
            query_id = int(match.group(1))
            with Database(self.db_path) as db:
                removed = db.remove_query(query_id)
            if not removed:
                raise _HTTPError(404, f"Query #{query_id} not found.")
            self._send_json(200, {"removed": query_id})
        except _HTTPError as exc:
            self._send_api_error(exc.status, exc.message)
        except (ScraperError, sqlite3.Error) as exc:
            self._send_api_error(400, str(exc))
        except Exception:
            self.logger.exception("Web UI DELETE request failed")
            self._send_api_error(500, "Internal server error.")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        self.logger.debug("%s - %s", self.address_string(), format % args)


def make_server(
    db_path: str | Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    session_dir: Optional[str | Path] = None,
    logger: Optional[logging.Logger] = None,
) -> ThreadingHTTPServer:
    resolved = Path(db_path).expanduser()
    resolved_sessions = (
        Path(session_dir).expanduser() if session_dir is not None else None
    )
    handler_cls = type(
        "BoundUIHandler",
        (UIHandler,),
        {
            "db_path": resolved,
            "session_dir": resolved_sessions,
            "logger": logger or logging.getLogger("webscraper.webui"),
        },
    )
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.daemon_threads = True
    return server


def serve_ui(
    db_path: str | Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    session_dir: Optional[str | Path] = None,
    logger: Optional[logging.Logger] = None,
) -> None:
    server = make_server(
        db_path,
        host=host,
        port=port,
        session_dir=session_dir,
        logger=logger,
    )
    log = logger or logging.getLogger("webscraper.webui")
    log.info(
        "Web UI listening on http://%s:%s/ (database: %s)", host, port, db_path
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()


def render_ui_html() -> str:
    return INDEX_HTML.replace("{{VERSION}}", __version__)


INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Web Scraper</title>
<link rel="stylesheet" href="/app.css">
<script src="/app.js" defer></script>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <div class="logo" aria-hidden="true">WS</div>
    <div>
      <h1>Web Scraper</h1>
      <p class="muted small" id="db-path">Local marketplace workspace</p>
    </div>
  </div>
  <div class="top-actions">
    <span class="muted small" id="last-updated">Loading&hellip;</span>
    <label class="check top-check"><input type="checkbox" id="auto-refresh" checked> Auto-refresh</label>
    <button type="button" class="btn ghost" id="refresh-btn">Refresh</button>
  </div>
</header>

<nav class="tabs" aria-label="Sections">
  <button type="button" class="tab active" data-tab="overview" aria-selected="true">Overview</button>
  <button type="button" class="tab" data-tab="scrape" aria-selected="false">New search</button>
  <button type="button" class="tab" data-tab="listings" aria-selected="false">Listings <span class="pill" id="nav-listings-count">0</span></button>
  <button type="button" class="tab" data-tab="queries" aria-selected="false">Saved queries <span class="pill" id="nav-queries-count">0</span></button>
  <button type="button" class="tab" data-tab="runs" aria-selected="false">Runs</button>
  <button type="button" class="tab" data-tab="sessions" aria-selected="false">Sessions</button>
</nav>

<div id="banner" class="banner" role="alert" hidden></div>

<main>
  <section class="panel active" id="tab-overview" aria-label="Overview">
    <div class="stat-grid">
      <div class="card stat">
        <span class="stat-label">Listings stored</span>
        <strong class="stat-value" id="stat-listings">0</strong>
        <span class="muted small">Across all saved searches</span>
      </div>
      <div class="card stat">
        <span class="stat-label">Saved queries</span>
        <strong class="stat-value" id="stat-queries">0 / 0</strong>
        <span class="muted small">Active / total</span>
      </div>
      <div class="card stat">
        <span class="stat-label">Runs recorded</span>
        <strong class="stat-value" id="stat-runs">0</strong>
        <span class="muted small">Scrape attempts in history</span>
      </div>
      <div class="card stat">
        <span class="stat-label">Last run</span>
        <strong class="stat-value stat-status" id="stat-last-run">Never</strong>
        <span class="muted small" id="stat-last-run-detail">Run a scrape to see activity</span>
      </div>
    </div>

    <div class="card quick-card">
      <div>
        <h2>Ready to find something?</h2>
        <p class="muted">Start a new search, browse stored listings, or re-run your active saved queries.</p>
      </div>
      <div class="actions">
        <button type="button" class="btn primary" data-goto="scrape">New search</button>
        <button type="button" class="btn" data-goto="listings">Browse listings</button>
        <button type="button" class="btn" data-goto="queries">Saved queries</button>
      </div>
    </div>

    <div class="grid two">
      <div class="card">
        <div class="card-head">
          <h2>Recent listings</h2>
          <button type="button" class="btn small ghost" data-goto="listings">View all</button>
        </div>
        <div id="overview-listings"><p class="empty">No listings yet. Start a new search.</p></div>
      </div>
      <div class="card">
        <div class="card-head">
          <h2>Recent runs</h2>
          <button type="button" class="btn small ghost" data-goto="runs">View all</button>
        </div>
        <div id="overview-runs"><p class="empty">No runs recorded yet.</p></div>
      </div>
    </div>
  </section>

  <section class="panel" id="tab-scrape" aria-label="New search">
    <div class="card">
      <div class="card-head">
        <div>
          <h2>New search</h2>
          <p class="muted">Run a scrape right away or save the search for later. Results are stored in SQLite automatically.</p>
        </div>
      </div>
      <form id="scrape-form" novalidate>
        <div class="form-grid">
          <label class="field">Site
            <select id="scrape-site" name="site" required aria-label="Site"></select>
          </label>
          <label class="field">Location
            <input type="text" id="scrape-location" name="location" placeholder="Location" autocomplete="off">
            <span class="hint" id="scrape-location-hint">Optional location hint</span>
          </label>
          <label class="field span-2">Search query
            <input type="text" id="scrape-query" name="query" placeholder="e.g. road bike" autocomplete="off">
            <span class="hint">Used to build the site search URL. Leave blank when using a direct URL.</span>
          </label>
          <label class="field span-2">Direct URL (optional)
            <input type="url" id="scrape-url" name="url" placeholder="https://www.ebay.ca/sch/i.html?_nkw=road+bike" autocomplete="off">
            <span class="hint">Overrides the query and location fields.</span>
          </label>
          <label class="field">Max items
            <input type="number" id="scrape-max-items" name="max_items" min="1" max="1000" step="1" value="50">
          </label>
          <label class="field">Max pages
            <input type="number" id="scrape-max-pages" name="max_pages" min="1" max="50" step="1" placeholder="Site default">
          </label>
        </div>

        <details class="advanced">
          <summary>Advanced options</summary>
          <div class="form-grid advanced-grid">
            <label class="field">Impersonation profile
              <select id="scrape-impersonate" name="impersonate">
                <option value="">Site default</option>
                <option value="chrome">chrome</option>
                <option value="firefox">firefox</option>
                <option value="safari">safari</option>
                <option value="edge">edge</option>
              </select>
              <span class="hint">curl_cffi browser profile; blank uses the site config default.</span>
            </label>
            <label class="field">Proxy URL (optional)
              <input type="text" id="scrape-proxy" name="proxy" placeholder="http://host:port or socks5://host:port" autocomplete="off">
            </label>
            <label class="check span-2"><input type="checkbox" id="scrape-save-session" checked> Save cookies back to the session file after scraping</label>
          </div>
        </details>

        <div class="actions form-actions">
          <button type="submit" class="btn primary" id="scrape-submit">Scrape now</button>
          <button type="button" class="btn" id="save-query-btn">Save query only</button>
        </div>
      </form>
    </div>

    <div class="card" id="scrape-result-card" hidden>
      <div class="card-head"><h2>Result</h2></div>
      <div id="scrape-result"></div>
    </div>
  </section>

  <section class="panel" id="tab-listings" aria-label="Listings">
    <div class="card">
      <form id="listing-filters" class="filter-grid" novalidate>
        <label class="field filter-search">Search
          <input type="search" id="filter-search" placeholder="Title, location or price text" autocomplete="off">
        </label>
        <label class="field">Site
          <select id="filter-site"><option value="">All sites</option></select>
        </label>
        <label class="field">Saved query
          <select id="filter-query"><option value="">All saved queries</option></select>
        </label>
        <label class="field">Min price
          <input type="number" id="filter-min-price" min="0" step="any" placeholder="0">
        </label>
        <label class="field">Max price
          <input type="number" id="filter-max-price" min="0" step="any" placeholder="Any">
        </label>
        <label class="field">Per page
          <select id="filter-limit">
            <option value="10">10</option>
            <option value="25" selected>25</option>
            <option value="50">50</option>
            <option value="100">100</option>
          </select>
        </label>
        <div class="filter-actions">
          <button type="submit" class="btn primary">Apply filters</button>
          <button type="button" class="btn ghost" id="filter-reset">Reset</button>
        </div>
      </form>
    </div>

    <div class="panel-head">
      <p class="muted" id="listings-summary">Loading listings&hellip;</p>
      <div class="actions">
        <button type="button" class="btn small export-btn" data-format="csv">Export CSV</button>
        <button type="button" class="btn small export-btn" data-format="json">Export JSON</button>
        <button type="button" class="btn small export-btn" data-format="jsonl">Export JSONL</button>
      </div>
    </div>

    <div id="listings-container" class="listing-grid"></div>

    <div class="pager">
      <button type="button" class="btn" id="prev-page" disabled>Previous</button>
      <span class="muted small" id="page-info">Page 1</span>
      <button type="button" class="btn" id="next-page" disabled>Next</button>
    </div>
  </section>

  <section class="panel" id="tab-queries" aria-label="Saved queries">
    <div class="panel-head">
      <div>
        <h2>Saved queries</h2>
        <p class="muted">Run a saved search again, pause active queries, or remove queries you no longer need.</p>
      </div>
      <div class="actions">
        <button type="button" class="btn primary" id="run-active-btn">Run all active</button>
        <button type="button" class="btn ghost" data-goto="scrape">Add query</button>
      </div>
    </div>

    <div id="queries-result" class="card" hidden></div>

    <div class="card table-wrap">
      <table>
        <thead>
          <tr>
            <th>ID</th>
            <th>Site</th>
            <th>Query</th>
            <th>Location</th>
            <th>Limits</th>
            <th>Listings</th>
            <th>Last run</th>
            <th>Status</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody id="queries-body">
          <tr><td colspan="9" class="empty">Loading saved queries&hellip;</td></tr>
        </tbody>
      </table>
    </div>
  </section>

  <section class="panel" id="tab-runs" aria-label="Runs">
    <div class="panel-head">
      <div>
        <h2>Run history</h2>
        <p class="muted">Every scrape attempt, including errors and warnings.</p>
      </div>
      <button type="button" class="btn ghost" id="refresh-runs-btn">Refresh</button>
    </div>
    <div class="card table-wrap">
      <table>
        <thead>
          <tr>
            <th>ID</th>
            <th>Site</th>
            <th>Query</th>
            <th>Status</th>
            <th>Results</th>
            <th>Pages</th>
            <th>When</th>
            <th>Details</th>
          </tr>
        </thead>
        <tbody id="runs-body">
          <tr><td colspan="8" class="empty">Loading runs&hellip;</td></tr>
        </tbody>
      </table>
    </div>
  </section>

  <section class="panel" id="tab-sessions" aria-label="Sessions">
    <div class="panel-head">
      <div>
        <h2>Cookie sessions</h2>
        <p class="muted">Import cookies you exported from your own browser when a site requires a login or challenges requests. Cookie values are never shown.</p>
      </div>
    </div>

    <div class="grid two sessions-layout">
      <div class="card">
        <h2>Import cookies</h2>
        <form id="cookie-form" novalidate>
          <div class="form-grid">
            <label class="field">Site
              <select id="cookie-site" aria-label="Cookie site"></select>
            </label>
            <label class="field">Domain override (optional)
              <input type="text" id="cookie-domain" placeholder=".facebook.com" autocomplete="off">
              <span class="hint">Used for raw Cookie headers or missing domains.</span>
            </label>
            <label class="field span-2">Load a cookie file
              <input type="file" id="cookie-file" accept=".txt,.json,text/plain,application/json">
              <span class="hint">The file is read in your browser and placed in the box below. Supported: cookies.txt, Playwright storage JSON, cookie JSON, raw Cookie header.</span>
            </label>
            <label class="field span-2">Cookie data
              <textarea id="cookie-text" rows="6" placeholder="Cookie: c_user=...; xs=...&#10;or paste a Netscape cookies.txt / JSON export"></textarea>
            </label>
          </div>
          <div class="actions form-actions">
            <button type="submit" class="btn primary" id="cookie-submit">Import cookies</button>
          </div>
        </form>
      </div>

      <div id="sessions-container" class="session-list">
        <p class="empty card">Loading sessions&hellip;</p>
      </div>
    </div>
  </section>
</main>

<footer class="footer">
  Web Scraper <span id="app-version">v{{VERSION}}</span> &middot; Runs locally on your machine &middot; Scraping and data changes happen only on this server.
</footer>

<div id="toasts" class="toasts" aria-live="polite" aria-atomic="false"></div>
</body>
</html>
"""

APP_CSS = """:root {
  color-scheme: dark;
  --bg: #0a0f16;
  --surface: #111923;
  --surface-2: #172230;
  --surface-3: #1d2b3c;
  --border: #243243;
  --border-strong: #34475e;
  --text: #e8f0f8;
  --text-soft: #c4d1e0;
  --muted: #8fa1b5;
  --accent: #6ab3ff;
  --accent-strong: #3d8ce8;
  --accent-ink: #041221;
  --ok: #66d99a;
  --warn: #f1b865;
  --err: #ff8585;
  --radius: 14px;
  --shadow: 0 18px 42px rgba(0, 0, 0, 0.22);
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
}

*,
*::before,
*::after {
  box-sizing: border-box;
}

html {
  min-height: 100%;
}

body {
  margin: 0;
  min-height: 100vh;
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  font-size: 14px;
  line-height: 1.5;
  color: var(--text);
  background:
    radial-gradient(900px 420px at 12% -8%, rgba(56, 132, 255, 0.13), transparent 65%),
    radial-gradient(700px 360px at 95% 0%, rgba(133, 92, 255, 0.09), transparent 65%),
    var(--bg);
}

h1,
h2,
h3,
p {
  margin-top: 0;
}

h1 {
  margin-bottom: 2px;
  font-size: 20px;
  letter-spacing: -0.01em;
}

h2 {
  margin-bottom: 8px;
  font-size: 16px;
  letter-spacing: -0.005em;
}

h3 {
  font-size: 15px;
}

a {
  color: var(--accent);
  text-decoration: none;
}

a:hover {
  text-decoration: underline;
}

button,
input,
select,
textarea {
  font: inherit;
}

input,
select,
textarea {
  width: 100%;
  padding: 9px 11px;
  color: var(--text);
  background: #0c131c;
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  outline: none;
  transition: border-color 0.12s ease, box-shadow 0.12s ease;
}

input::placeholder,
textarea::placeholder {
  color: #63778d;
}

input:hover,
select:hover,
textarea:hover {
  border-color: #45607e;
}

input:focus,
select:focus,
textarea:focus,
button:focus-visible {
  border-color: var(--accent);
  outline: 2px solid rgba(106, 179, 255, 0.35);
  outline-offset: 1px;
}

textarea {
  min-height: 120px;
  resize: vertical;
  font-family: var(--mono);
  font-size: 12px;
}

input[type="file"] {
  padding: 7px;
}

input[type="checkbox"] {
  width: 16px;
  height: 16px;
  padding: 0;
  accent-color: var(--accent-strong);
}

[hidden] {
  display: none !important;
}

.muted {
  color: var(--muted);
}

.small {
  font-size: 12px;
}

.mono {
  font-family: var(--mono);
}

.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  max-width: 1440px;
  margin: 0 auto;
  padding: 22px clamp(16px, 4vw, 40px) 14px;
}

.brand {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.brand p {
  margin: 0;
  overflow-wrap: anywhere;
}

.logo {
  display: grid;
  place-items: center;
  flex: 0 0 auto;
  width: 42px;
  height: 42px;
  color: #04101c;
  font-weight: 800;
  letter-spacing: 0.04em;
  background: linear-gradient(135deg, #7ec2ff, #8f7bff);
  border-radius: 12px;
  box-shadow: 0 8px 24px rgba(89, 148, 255, 0.28);
}

.top-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
}

.top-check {
  font-size: 12px;
}

.tabs {
  display: flex;
  gap: 4px;
  max-width: 1440px;
  margin: 0 auto;
  padding: 0 clamp(16px, 4vw, 40px);
  overflow-x: auto;
  border-bottom: 1px solid var(--border);
  scrollbar-width: thin;
}

.tab {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 11px 13px;
  color: var(--muted);
  white-space: nowrap;
  cursor: pointer;
  background: transparent;
  border: 0;
  border-bottom: 2px solid transparent;
  border-radius: 8px 8px 0 0;
  transition: color 0.12s ease, background 0.12s ease, border-color 0.12s ease;
}

.tab:hover {
  color: var(--text);
  background: rgba(255, 255, 255, 0.03);
}

.tab.active {
  color: var(--text);
  border-bottom-color: var(--accent);
}

.pill {
  min-width: 22px;
  padding: 1px 6px;
  color: var(--text-soft);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  text-align: center;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 999px;
}

main {
  max-width: 1440px;
  margin: 0 auto;
  padding: 22px clamp(16px, 4vw, 40px) 40px;
}

.panel {
  display: none;
}

.panel.active {
  display: block;
  animation: panel-in 0.16s ease;
}

@keyframes panel-in {
  from {
    opacity: 0;
    transform: translateY(3px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.card {
  padding: 18px;
  background:
    linear-gradient(180deg, rgba(255, 255, 255, 0.02), transparent 55%),
    var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
}

.card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
  margin-bottom: 14px;
}

.card-head h2 {
  margin-bottom: 4px;
}

.card-head p {
  margin-bottom: 0;
}

.quick-card {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin: 18px 0;
  background:
    radial-gradient(520px 160px at 0% 0%, rgba(106, 179, 255, 0.12), transparent 70%),
    var(--surface);
}

.quick-card h2 {
  margin-bottom: 4px;
}

.quick-card p {
  margin-bottom: 0;
}

.stat-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 14px;
}

.stat {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-height: 124px;
}

.stat-label {
  color: var(--muted);
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.07em;
  text-transform: uppercase;
}

.stat-value {
  margin: 4px 0 2px;
  font-size: 28px;
  font-variant-numeric: tabular-nums;
  line-height: 1.15;
  letter-spacing: -0.02em;
}

.stat-status {
  font-size: 22px;
  text-transform: capitalize;
}

.grid {
  display: grid;
  gap: 16px;
}

.grid.two {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.panel-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 0 0 14px;
}

.panel-head h2 {
  margin-bottom: 4px;
}

.panel-head p {
  margin-bottom: 0;
}

#tab-listings .panel-head {
  margin-top: 16px;
}

.actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.form-actions {
  margin-top: 16px;
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 8px 13px;
  color: var(--text);
  font-weight: 600;
  line-height: 1.25;
  white-space: nowrap;
  cursor: pointer;
  background: var(--surface-2);
  border: 1px solid var(--border-strong);
  border-radius: 9px;
  transition: background 0.12s ease, border-color 0.12s ease, transform 0.08s ease;
}

.btn:hover:not(:disabled) {
  background: var(--surface-3);
  border-color: #48627f;
}

.btn:active:not(:disabled) {
  transform: translateY(1px);
}

.btn:disabled {
  cursor: not-allowed;
  opacity: 0.48;
}

.btn.primary {
  color: var(--accent-ink);
  background: linear-gradient(180deg, #7cc0ff, #58a5f5);
  border-color: #7cc0ff;
}

.btn.primary:hover:not(:disabled) {
  background: linear-gradient(180deg, #8dcaff, #66aef8);
  border-color: #9bd2ff;
}

.btn.ghost {
  color: var(--text-soft);
  background: transparent;
}

.btn.ghost:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.05);
}

.btn.danger {
  color: #ffb3b3;
  border-color: rgba(255, 133, 133, 0.35);
  background: rgba(255, 133, 133, 0.07);
}

.btn.danger:hover:not(:disabled) {
  background: rgba(255, 133, 133, 0.14);
  border-color: rgba(255, 133, 133, 0.5);
}

.btn.small {
  padding: 5px 9px;
  font-size: 12px;
  border-radius: 8px;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  color: var(--text-soft);
  font-size: 13px;
  font-weight: 550;
}

.field .hint,
.hint {
  color: var(--muted);
  font-size: 11.5px;
  font-weight: 400;
  line-height: 1.4;
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

.span-2 {
  grid-column: 1 / -1;
}

.check {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--text-soft);
  cursor: pointer;
}

.advanced {
  margin-top: 16px;
  padding: 11px 13px;
  background: rgba(255, 255, 255, 0.018);
  border: 1px solid var(--border);
  border-radius: 11px;
}

.advanced summary {
  color: var(--text-soft);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  user-select: none;
}

.advanced-grid {
  margin-top: 14px;
}

.filter-grid {
  display: grid;
  grid-template-columns: minmax(180px, 1.7fr) repeat(5, minmax(120px, 1fr)) auto;
  gap: 12px;
  align-items: end;
}

.filter-actions {
  display: flex;
  gap: 8px;
}

.table-wrap {
  padding: 0;
  overflow-x: auto;
}

table {
  width: 100%;
  min-width: 880px;
  border-collapse: collapse;
  font-size: 13px;
}

th,
td {
  padding: 11px 12px;
  text-align: left;
  vertical-align: top;
  border-bottom: 1px solid var(--border);
}

th {
  position: sticky;
  top: 0;
  z-index: 1;
  color: var(--muted);
  font-size: 11px;
  font-weight: 650;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  background: var(--surface);
}

tbody tr:hover {
  background: rgba(106, 179, 255, 0.04);
}

tbody tr:last-child td {
  border-bottom: 0;
}

td.empty,
.empty {
  padding: 26px 16px;
  color: var(--muted);
  text-align: center;
}

.cell-title {
  color: var(--text);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.actions-cell {
  white-space: nowrap;
}

.actions-cell .btn {
  margin: 0 3px 3px 0;
}

.error-text {
  max-width: 280px;
  margin-top: 4px;
  overflow: hidden;
  color: #ffb0b0;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.detail-text {
  max-width: 320px;
  overflow-wrap: anywhere;
}

.badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  color: #c9d6e5;
  font-size: 10.5px;
  font-weight: 650;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  white-space: nowrap;
  background: var(--surface-2);
  border: 1px solid var(--border-strong);
  border-radius: 999px;
}

.badge.ok {
  color: #8be8b2;
  background: rgba(102, 217, 154, 0.1);
  border-color: rgba(102, 217, 154, 0.35);
}

.badge.err {
  color: #ffadad;
  background: rgba(255, 133, 133, 0.1);
  border-color: rgba(255, 133, 133, 0.38);
}

.badge.warn {
  color: #f6cb8c;
  background: rgba(241, 184, 101, 0.1);
  border-color: rgba(241, 184, 101, 0.38);
}

.badge.muted {
  color: var(--muted);
}

.badge.site {
  color: #acccff;
  letter-spacing: 0;
  text-transform: none;
  background: rgba(106, 179, 255, 0.09);
  border-color: rgba(106, 179, 255, 0.28);
}

.listing-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(255px, 1fr));
  gap: 16px;
}

.grid-full {
  grid-column: 1 / -1;
}

.listing-card {
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  box-shadow: 0 12px 28px rgba(0, 0, 0, 0.16);
  transition: transform 0.14s ease, border-color 0.14s ease;
}

.listing-card:hover {
  border-color: var(--border-strong);
  transform: translateY(-2px);
}

.thumb {
  display: block;
  aspect-ratio: 4 / 3;
  overflow: hidden;
  background: #0c131c;
}

.thumb img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.thumb.placeholder {
  display: grid;
  place-items: center;
  color: #60758c;
  font-size: 12px;
  background:
    linear-gradient(135deg, rgba(106, 179, 255, 0.05), transparent 60%),
    repeating-linear-gradient(45deg, #0c131c, #0c131c 12px, #0e1721 12px, #0e1721 24px);
}

.listing-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
}

.listing-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.price {
  color: #b9e0ff;
  font-weight: 750;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.listing-body h3 {
  display: -webkit-box;
  margin: 0;
  overflow: hidden;
  font-size: 14.5px;
  line-height: 1.38;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

.listing-body h3 a {
  color: var(--text);
}

.listing-body h3 a:hover {
  color: var(--accent);
  text-decoration: none;
}

.listing-location {
  margin: 0;
  color: #b8c6d6;
  font-size: 12.5px;
}

.listing-body .muted {
  margin: 0;
  overflow-wrap: anywhere;
}

.pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 14px;
  margin-top: 20px;
}

.summary {
  padding: 14px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 11px;
}

.summary + .summary {
  margin-top: 10px;
}

.summary-title {
  margin-bottom: 10px;
  font-weight: 650;
  overflow-wrap: anywhere;
}

.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(105px, 1fr));
  gap: 12px;
}

.summary-grid strong {
  font-size: 16px;
  font-variant-numeric: tabular-nums;
}

.summary .actions {
  margin-top: 12px;
}

.error-box,
.warning-box,
.info-box {
  padding: 11px 13px;
  overflow-wrap: anywhere;
  border: 1px solid;
  border-radius: 10px;
}

.error-box {
  color: #ffc6c6;
  background: rgba(255, 133, 133, 0.08);
  border-color: rgba(255, 133, 133, 0.36);
}

.warning-box {
  margin-top: 10px;
  color: #f6d5a1;
  font-size: 13px;
  background: rgba(241, 184, 101, 0.08);
  border-color: rgba(241, 184, 101, 0.36);
}

.info-box {
  color: var(--text-soft);
  background: rgba(106, 179, 255, 0.06);
  border-color: rgba(106, 179, 255, 0.22);
}

.banner {
  max-width: 1360px;
  margin: 14px auto 0;
  padding: 11px 16px;
  color: #ffc6c6;
  background: rgba(255, 133, 133, 0.09);
  border: 1px solid rgba(255, 133, 133, 0.35);
  border-radius: 10px;
  overflow-wrap: anywhere;
}

#toasts {
  position: fixed;
  right: 18px;
  bottom: 18px;
  z-index: 100;
  display: flex;
  flex-direction: column;
  gap: 9px;
  width: min(380px, calc(100vw - 36px));
  pointer-events: none;
}

.toast {
  padding: 11px 13px;
  color: var(--text);
  font-size: 13px;
  line-height: 1.4;
  overflow-wrap: anywhere;
  pointer-events: auto;
  background: #1a2738;
  border: 1px solid var(--border-strong);
  border-left: 3px solid var(--accent);
  border-radius: 10px;
  box-shadow: 0 14px 34px rgba(0, 0, 0, 0.4);
  animation: toast-in 0.18s ease;
}

.toast.success {
  border-left-color: var(--ok);
}

.toast.error {
  border-left-color: var(--err);
}

.toast.info {
  border-left-color: var(--accent);
}

.toast.out {
  opacity: 0;
  transform: translateY(4px);
  transition: opacity 0.2s ease, transform 0.2s ease;
}

@keyframes toast-in {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.mini-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 0;
  border-bottom: 1px solid var(--border);
}

.mini-row:first-child {
  padding-top: 0;
}

.mini-row:last-child {
  padding-bottom: 0;
  border-bottom: 0;
}

.mini-main {
  min-width: 0;
}

.mini-title {
  font-weight: 600;
  line-height: 1.35;
  overflow-wrap: anywhere;
}

.mini-title a {
  color: var(--text);
}

.mini-title a:hover {
  color: var(--accent);
}

.mini-side {
  flex: 0 0 auto;
  max-width: 45%;
  text-align: right;
}

.mini-price {
  color: #b9e0ff;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.sessions-layout {
  align-items: start;
}

.session-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.session-list .empty {
  margin: 0;
}

.session-card h3 {
  margin: 0;
}

.session-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 6px;
}

.session-card p {
  margin-bottom: 10px;
}

.session-card .path {
  overflow-wrap: anywhere;
}

.chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 8px;
}

.chip {
  display: inline-block;
  padding: 2px 7px;
  color: var(--text-soft);
  font-family: var(--mono);
  font-size: 11px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 6px;
}

.footer {
  max-width: 1440px;
  margin: 0 auto;
  padding: 0 clamp(16px, 4vw, 40px) 26px;
  color: var(--muted);
  font-size: 12px;
  text-align: center;
}

@media (max-width: 1120px) {
  .filter-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .filter-search {
    grid-column: 1 / -1;
  }

  .filter-actions {
    grid-column: 1 / -1;
  }

  .stat-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 820px) {
  .grid.two,
  .form-grid {
    grid-template-columns: 1fr;
  }

  .span-2 {
    grid-column: auto;
  }

  .topbar {
    align-items: flex-start;
  }

  .filter-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .mini-row {
    flex-direction: column;
    gap: 4px;
  }

  .mini-side {
    max-width: none;
    text-align: left;
  }
}

@media (max-width: 560px) {
  .stat-grid,
  .filter-grid {
    grid-template-columns: 1fr;
  }

  .tabs {
    padding-right: 8px;
    padding-left: 8px;
  }

  .tab {
    padding: 10px 10px;
  }

  .card {
    padding: 15px;
  }

  .top-actions {
    gap: 8px;
  }
}

@media (prefers-reduced-motion: reduce) {
  *,
  *::before,
  *::after {
    scroll-behavior: auto !important;
    animation: none !important;
    transition: none !important;
  }
}
"""

APP_JS = """'use strict';

const UI_HEADER = 'X-Requested-With';
const UI_HEADER_VALUE = 'webscraper-ui';
const REFRESH_MS = 5000;

const state = {
  sites: [],
  queries: [],
  runs: [],
  sessions: [],
  overview: null,
  listings: { rows: [], total: 0, limit: 25, offset: 0 },
  filters: { site: '', queryId: '', search: '', minPrice: '', maxPrice: '', limit: 25, offset: 0 },
  busy: false,
  refreshing: false,
  activeTab: 'overview',
};

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[ch]));
}

function safeUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(String(value), window.location.origin);
    if (url.protocol === 'http:' || url.protocol === 'https:') return url.href;
  } catch (err) {}
  return null;
}

function fmtNumber(value) {
  const number = Number(value || 0);
  return Number.isNaN(number) ? '0' : number.toLocaleString();
}

function fmtTime(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString();
}

function fmtPrice(row) {
  if (row.price !== null && row.price !== undefined && row.price !== '') {
    const number = Number(row.price);
    if (!Number.isNaN(number)) {
      const amount = number.toLocaleString(undefined, { minimumFractionDigits: 0, maximumFractionDigits: 2 });
      return (row.currency ? row.currency + ' ' : '') + amount;
    }
  }
  return row.price_raw || 'Price N/A';
}

function queryLabel(query) {
  return query.query || query.url || ('Query #' + query.id);
}

function statusBadge(status) {
  const value = status || 'unknown';
  const cls = value === 'success' ? 'ok' : value === 'error' ? 'err' : value === 'running' ? 'warn' : '';
  return '<span class="badge ' + cls + '">' + esc(value) + '</span>';
}

function buildQueryString(params) {
  const search = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== '' && value !== null && value !== undefined) search.set(key, String(value));
  });
  const text = search.toString();
  return text ? '?' + text : '';
}

function currentListingParams() {
  const filters = state.filters;
  return {
    site: filters.site,
    query_id: filters.queryId,
    search: filters.search,
    min_price: filters.minPrice,
    max_price: filters.maxPrice,
    limit: filters.limit,
    offset: filters.offset,
  };
}

async function api(path, options = {}) {
  const method = options.method || 'GET';
  const request = { method, headers: {} };
  if (method !== 'GET') request.headers[UI_HEADER] = UI_HEADER_VALUE;
  if (options.body !== undefined) {
    request.headers['Content-Type'] = 'application/json';
    request.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, request);
  const contentType = response.headers.get('content-type') || '';
  let data = null;
  if (contentType.includes('application/json')) {
    data = await response.json().catch(() => null);
  } else {
    data = await response.text().catch(() => '');
  }
  if (!response.ok) {
    const message = data && typeof data === 'object' && data.error
      ? data.error
      : 'Request failed (HTTP ' + response.status + ')';
    throw new Error(message);
  }
  return data;
}

function toast(message, kind = 'info') {
  const node = document.createElement('div');
  node.className = 'toast ' + kind;
  node.textContent = message;
  $('toasts').appendChild(node);
  window.setTimeout(() => {
    node.classList.add('out');
    window.setTimeout(() => node.remove(), 250);
  }, 4600);
}

function setBanner(message) {
  const banner = $('banner');
  if (!message) {
    banner.hidden = true;
    banner.textContent = '';
    return;
  }
  banner.textContent = message;
  banner.hidden = false;
}

async function withBusy(button, busyLabel, task) {
  if (state.busy) return;
  state.busy = true;
  const original = button ? button.textContent : null;
  if (button) {
    button.disabled = true;
    button.textContent = busyLabel;
  }
  try {
    return await task();
  } finally {
    state.busy = false;
    if (button) {
      button.disabled = false;
      button.textContent = original;
    }
  }
}

function showTab(tab) {
  const buttons = Array.from(document.querySelectorAll('.tab'));
  if (!buttons.some((button) => button.dataset.tab === tab)) tab = 'overview';
  state.activeTab = tab;
  buttons.forEach((button) => {
    const active = button.dataset.tab === tab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  document.querySelectorAll('.panel').forEach((panel) => {
    panel.classList.toggle('active', panel.id === 'tab-' + tab);
  });
  try {
    window.history.replaceState(null, '', '#' + tab);
  } catch (err) {}
  window.scrollTo(0, 0);
}

function optionHtml(value, label) {
  return '<option value="' + esc(value) + '">' + esc(label) + '</option>';
}

function fillSelect(select, placeholder, options) {
  if (!select) return;
  const previous = select.value;
  let html = placeholder === null ? '' : optionHtml('', placeholder);
  html += options.map((option) => optionHtml(option.value, option.label)).join('');
  select.innerHTML = html;
  if (options.some((option) => String(option.value) === previous)) {
    select.value = previous;
  } else if (placeholder === null && options.length) {
    select.value = String(options[0].value);
  } else {
    select.value = '';
  }
}

function populateSiteSelects() {
  const options = state.sites.map((site) => ({
    value: site.site,
    label: (site.display_name || site.site) + ' (' + site.site + ')',
  }));
  fillSelect($('scrape-site'), null, options);
  fillSelect($('filter-site'), 'All sites', options);
  fillSelect($('cookie-site'), null, options);
  updateLocationHint();
}

function updateLocationHint() {
  const hints = {
    facebook_marketplace: ['Marketplace region slug, e.g. toronto or nyc', 'toronto'],
    craigslist: ['Craigslist region subdomain, e.g. sfbay or toronto', 'sfbay'],
    ebay: ['Optional postal code, e.g. M5V 2T6', 'Postal code (optional)'],
  };
  const info = hints[$('scrape-site').value] || ['Optional location hint', 'Location'];
  $('scrape-location-hint').textContent = info[0];
  $('scrape-location').placeholder = info[1];
}

function syncQueryFilterOptions() {
  const options = state.queries.map((query) => ({
    value: String(query.id),
    label: '#' + query.id + ' ' + query.site + ': ' + queryLabel(query),
  }));
  fillSelect($('filter-query'), 'All saved queries', options);
}

async function loadSites() {
  const data = await api('/api/sites');
  state.sites = data.sites || [];
  populateSiteSelects();
}

async function loadListings() {
  const data = await api('/api/listings' + buildQueryString(currentListingParams()));
  state.listings = {
    rows: data.listings || [],
    total: data.total || 0,
    limit: data.limit || state.filters.limit,
    offset: data.offset || 0,
  };
  if (state.listings.rows.length === 0 && state.listings.total > 0 && state.listings.offset > 0) {
    state.filters.offset = 0;
    return loadListings();
  }
  renderListings();
}

async function refreshAll() {
  if (state.refreshing) return;
  state.refreshing = true;
  try {
    const [overview, queries, runs, sessions, listings] = await Promise.all([
      api('/api/overview'),
      api('/api/queries'),
      api('/api/runs' + buildQueryString({ limit: 50 })),
      api('/api/sessions'),
      api('/api/listings' + buildQueryString(currentListingParams())),
    ]);
    state.overview = overview;
    state.queries = queries.queries || [];
    state.runs = runs.runs || [];
    state.sessions = sessions.sessions || [];
    state.listings = {
      rows: listings.listings || [],
      total: listings.total || 0,
      limit: listings.limit || state.filters.limit,
      offset: listings.offset || state.filters.offset,
    };
    if (!state.sites.length && Array.isArray(overview.sites)) {
      state.sites = overview.sites;
      populateSiteSelects();
    }
    const selectedQueryExists = !state.filters.queryId
      || state.queries.some((query) => String(query.id) === String(state.filters.queryId));
    if (!selectedQueryExists) {
      state.filters.queryId = '';
      state.filters.offset = 0;
      await loadListings();
    }
    syncQueryFilterOptions();
    renderAll();
    setBanner('');
    $('last-updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
  } catch (err) {
    setBanner('Could not refresh data: ' + err.message);
  } finally {
    state.refreshing = false;
  }
}

function miniListingHtml(row) {
  const url = safeUrl(row.url);
  const title = url
    ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(row.title || 'Untitled listing') + '</a>'
    : esc(row.title || 'Untitled listing');
  const place = [row.site, row.location].filter(Boolean).join(' · ');
  return '<div class="mini-row">'
    + '<div class="mini-main"><div class="mini-title">' + title + '</div>'
    + '<div class="muted small">' + esc(place) + '</div></div>'
    + '<div class="mini-price">' + esc(fmtPrice(row)) + '</div>'
    + '</div>';
}

function miniRunHtml(run) {
  const label = run.query || run.url || ('Query #' + (run.query_id || ''));
  return '<div class="mini-row">'
    + '<div class="mini-main"><div class="mini-title">' + esc(label) + '</div>'
    + '<div class="muted small">' + esc(run.site || '') + ' · ' + esc(fmtTime(run.started_at)) + '</div></div>'
    + '<div class="mini-side">' + statusBadge(run.status)
    + '<div class="muted small">' + fmtNumber(run.listings_new) + ' new / ' + fmtNumber(run.listings_found) + ' found</div>'
    + '</div></div>';
}

function renderNavCounts() {
  const stats = (state.overview && state.overview.stats) || {};
  $('nav-listings-count').textContent = fmtNumber(stats.listings || 0);
  $('nav-queries-count').textContent = fmtNumber((state.queries || []).length);
}

function renderOverview() {
  const overview = state.overview || {};
  const stats = overview.stats || {};
  $('stat-listings').textContent = fmtNumber(stats.listings || 0);
  $('stat-queries').textContent = fmtNumber(stats.active_queries || 0) + ' / ' + fmtNumber(stats.queries || 0);
  $('stat-runs').textContent = fmtNumber(stats.runs || 0);
  if (stats.database) $('db-path').textContent = 'Database: ' + stats.database;
  const lastRun = stats.last_run || overview.last_run;
  if (lastRun) {
    $('stat-last-run').textContent = lastRun.status || 'running';
    const site = lastRun.site ? lastRun.site + ' · ' : '';
    $('stat-last-run-detail').textContent = site + fmtTime(lastRun.finished_at || lastRun.started_at);
  } else {
    $('stat-last-run').textContent = 'Never';
    $('stat-last-run-detail').textContent = 'Run a scrape to see activity';
  }
  const listings = overview.recent_listings || [];
  $('overview-listings').innerHTML = listings.length
    ? listings.map(miniListingHtml).join('')
    : '<p class="empty">No listings yet. Start a new search.</p>';
  const runs = overview.recent_runs || [];
  $('overview-runs').innerHTML = runs.length
    ? runs.map(miniRunHtml).join('')
    : '<p class="empty">No runs recorded yet.</p>';
}

function listingCardHtml(row) {
  const url = safeUrl(row.url);
  const image = safeUrl(row.image);
  let thumb;
  if (image) {
    const imageTag = '<img src="' + esc(image) + '" alt="" loading="lazy" referrerpolicy="no-referrer">';
    thumb = url
      ? '<a class="thumb" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + imageTag + '</a>'
      : '<div class="thumb">' + imageTag + '</div>';
  } else {
    thumb = '<div class="thumb placeholder"><span>No image</span></div>';
  }
  const title = url
    ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(row.title || 'Untitled listing') + '</a>'
    : esc(row.title || 'Untitled listing');
  const location = row.location ? '<p class="listing-location">' + esc(row.location) + '</p>' : '';
  const meta = [
    '#' + row.id,
    row.domain || '',
    row.listing_id ? 'ID ' + row.listing_id : '',
  ].filter(Boolean).map((part) => esc(part)).join(' · ');
  return '<article class="listing-card">' + thumb
    + '<div class="listing-body">'
    + '<div class="listing-top"><span class="badge site">' + esc(row.site || '') + '</span>'
    + '<span class="price">' + esc(fmtPrice(row)) + '</span></div>'
    + '<h3>' + title + '</h3>' + location
    + '<p class="muted small">Seen ' + esc(fmtTime(row.last_seen_at)) + (meta ? ' · ' + meta : '') + '</p>'
    + '</div></article>';
}

function renderListings() {
  const data = state.listings;
  const rows = data.rows || [];
  const total = Number(data.total || 0);
  const limit = Number(data.limit || state.filters.limit || 25);
  const offset = Number(data.offset || 0);
  const start = total === 0 ? 0 : offset + 1;
  const end = Math.min(offset + rows.length, total);
  $('listings-summary').textContent = total
    ? 'Showing ' + fmtNumber(start) + '–' + fmtNumber(end) + ' of ' + fmtNumber(total) + ' listing(s)'
    : 'No listings match these filters.';
  const pages = Math.max(1, Math.ceil(total / limit));
  $('page-info').textContent = 'Page ' + (Math.floor(offset / limit) + 1) + ' of ' + pages;
  $('prev-page').disabled = offset <= 0;
  $('next-page').disabled = offset + limit >= total;
  document.querySelectorAll('.export-btn').forEach((button) => {
    button.disabled = total === 0;
  });
  if (!rows.length) {
    const hasFilters = state.filters.site || state.filters.queryId || state.filters.search
      || state.filters.minPrice || state.filters.maxPrice;
    $('listings-container').innerHTML = '<div class="card empty grid-full">'
      + (hasFilters ? 'No listings match these filters. Try clearing or widening them.' : 'No listings stored yet. Start a new search to collect some.')
      + '</div>';
    return;
  }
  $('listings-container').innerHTML = rows.map(listingCardHtml).join('');
}

function renderQueries() {
  const body = $('queries-body');
  if (!state.queries.length) {
    body.innerHTML = '<tr><td colspan="9" class="empty">No saved queries yet. Use <strong>New search</strong> to scrape or save one.</td></tr>';
    return;
  }
  body.innerHTML = state.queries.map((query) => {
    const label = queryLabel(query);
    const labelHtml = query.url
      ? '<span class="cell-title">' + esc(label) + '</span><div class="muted small mono">' + esc(query.url) + '</div>'
      : '<span class="cell-title">' + esc(label) + '</span>';
    const limits = fmtNumber(query.max_items || 0) + (query.max_pages ? ' / ' + fmtNumber(query.max_pages) + ' pg' : '');
    const lastRun = statusBadge(query.last_status)
      + (query.last_run_at ? '<div class="muted small">' + esc(fmtTime(query.last_run_at)) + '</div>' : '')
      + (query.last_error ? '<div class="error-text small" title="' + esc(query.last_error) + '">' + esc(query.last_error) + '</div>' : '');
    const toggleAction = query.active ? 'disable' : 'enable';
    return '<tr>'
      + '<td>#' + esc(query.id) + '</td>'
      + '<td><span class="badge site">' + esc(query.site) + '</span></td>'
      + '<td class="detail-text">' + labelHtml + '</td>'
      + '<td>' + esc(query.location || '—') + '</td>'
      + '<td>' + esc(limits) + '</td>'
      + '<td>' + fmtNumber(query.listing_count || 0) + '</td>'
      + '<td>' + lastRun + '</td>'
      + '<td><span class="badge ' + (query.active ? 'ok' : 'muted') + '">' + (query.active ? 'active' : 'paused') + '</span></td>'
      + '<td class="actions-cell">'
      + '<button class="btn small primary" data-query-action="run" data-id="' + esc(query.id) + '" type="button">Run</button>'
      + '<button class="btn small" data-query-action="' + toggleAction + '" data-id="' + esc(query.id) + '" type="button">' + (query.active ? 'Disable' : 'Enable') + '</button>'
      + '<button class="btn small danger" data-query-action="delete" data-id="' + esc(query.id) + '" type="button">Delete</button>'
      + '</td></tr>';
  }).join('');
}

function renderRuns() {
  const body = $('runs-body');
  if (!state.runs.length) {
    body.innerHTML = '<tr><td colspan="8" class="empty">No runs recorded yet. Start a new search to see run history.</td></tr>';
    return;
  }
  body.innerHTML = state.runs.map((run) => {
    const warnings = Array.isArray(run.warnings) ? run.warnings : [];
    let details = '<span class="muted">—</span>';
    if (run.error) {
      details = '<span class="error-text detail-text" title="' + esc(run.error) + '">' + esc(run.error) + '</span>';
    } else if (warnings.length) {
      const text = warnings.join('; ');
      details = '<span class="muted small detail-text" title="' + esc(text) + '">' + esc(text) + '</span>';
    }
    const when = esc(fmtTime(run.started_at))
      + (run.finished_at ? '<div class="muted small">Finished ' + esc(fmtTime(run.finished_at)) + '</div>' : '');
    const queryText = run.query || run.url || '—';
    return '<tr>'
      + '<td>#' + esc(run.id) + '</td>'
      + '<td><span class="badge site">' + esc(run.site) + '</span></td>'
      + '<td class="detail-text"><span class="cell-title">' + esc(queryText) + '</span>'
      + (run.location ? '<div class="muted small">' + esc(run.location) + '</div>' : '') + '</td>'
      + '<td>' + statusBadge(run.status) + '</td>'
      + '<td><strong>' + fmtNumber(run.listings_new) + '</strong> new'
      + '<div class="muted small">' + fmtNumber(run.listings_found) + ' found · ' + fmtNumber(run.listings_updated) + ' updated</div></td>'
      + '<td>' + fmtNumber(run.pages_visited) + '</td>'
      + '<td>' + when + '</td>'
      + '<td class="detail-text">' + details + '</td>'
      + '</tr>';
  }).join('');
}

function renderSessions() {
  const container = $('sessions-container');
  if (!state.sessions.length) {
    container.innerHTML = '<p class="empty card">No session information available.</p>';
    return;
  }
  container.innerHTML = state.sessions.map((session) => {
    if (session.error) {
      return '<article class="card session-card"><div class="session-head"><div><h3>' + esc(session.display_name || session.site) + '</h3>'
        + '<span class="muted small mono">' + esc(session.site) + '</span></div></div>'
        + '<div class="error-box">' + esc(session.error) + '</div></article>';
    }
    const cookies = Array.isArray(session.cookies) ? session.cookies : [];
    const chips = cookies.slice(0, 10).map((cookie) => {
      const title = (cookie.name || '') + (cookie.domain ? ' @ ' + cookie.domain : '');
      return '<span class="chip" title="' + esc(title) + '">' + esc(cookie.name || '?') + '</span>';
    }).join('') + (cookies.length > 10 ? '<span class="chip">+' + (cookies.length - 10) + '</span>' : '');
    const updated = session.saved_at
      ? 'Saved ' + esc(fmtTime(session.saved_at))
      : (session.updated_at ? 'Updated ' + esc(fmtTime(session.updated_at)) : '');
    const body = session.exists
      ? '<p>' + fmtNumber(cookies.length) + ' cookie(s) stored. Values are hidden.<div class="chips">' + chips + '</div></p>'
        + (updated ? '<p class="muted small">' + updated + '</p>' : '')
      : '<p class="muted">No cookie file yet. Public pages may work without one.</p>';
    return '<article class="card session-card">'
      + '<div class="session-head"><div><h3>' + esc(session.display_name || session.site) + '</h3>'
      + '<span class="muted small mono">' + esc(session.site) + '</span></div>'
      + '<span class="badge ' + (session.exists ? 'ok' : 'muted') + '">' + (session.exists ? 'Session saved' : 'No session') + '</span></div>'
      + '<p class="muted small mono path">' + esc(session.session_file || '') + '</p>'
      + body
      + '<div class="actions"><button class="btn small danger" type="button" data-clear-session="' + esc(session.site) + '"'
      + (session.exists ? '' : ' disabled') + '>Clear session</button></div>'
      + '</article>';
  }).join('');
}

function renderAll() {
  renderNavCounts();
  renderOverview();
  renderListings();
  renderQueries();
  renderRuns();
  renderSessions();
}

function summaryCardHtml(summary) {
  const viewButton = summary.query_id !== null && summary.query_id !== undefined
    ? '<div class="actions"><button class="btn small" type="button" data-view-query="' + esc(summary.query_id) + '">View listings</button></div>'
    : '';
  if (summary.status === 'error') {
    return '<div class="summary"><div class="error-box"><strong>Error</strong> '
      + esc(summary.site || '') + ' ' + esc(summary.query || '') + ' — ' + esc(summary.error || 'Unknown error')
      + '</div>' + viewButton + '</div>';
  }
  const warnings = Array.isArray(summary.warnings) && summary.warnings.length
    ? '<div class="warning-box"><strong>Warnings:</strong><br>' + summary.warnings.map((warning) => esc(warning)).join('<br>') + '</div>'
    : '';
  const title = (summary.site || '') + (summary.query ? ': ' + summary.query : (summary.url ? ': ' + summary.url : ''));
  const hasDuration = summary.duration_seconds !== null && summary.duration_seconds !== undefined;
  const duration = hasDuration ? esc(summary.duration_seconds) + 's' : '—';
  return '<div class="summary">'
    + '<div class="summary-title">' + esc(title) + '</div>'
    + '<div class="summary-grid">'
    + '<div><span class="muted small">Status</span><div>' + statusBadge(summary.status) + '</div></div>'
    + '<div><span class="muted small">Listings</span><div><strong>' + fmtNumber(summary.listings) + '</strong></div></div>'
    + '<div><span class="muted small">New</span><div><strong>' + fmtNumber(summary.new_listings) + '</strong></div></div>'
    + '<div><span class="muted small">Updated</span><div><strong>' + fmtNumber(summary.updated_listings) + '</strong></div></div>'
    + '<div><span class="muted small">Pages</span><div><strong>' + fmtNumber(summary.pages_visited) + '</strong></div></div>'
    + '<div><span class="muted small">Duration</span><div><strong>' + duration + '</strong></div></div>'
    + '</div>' + warnings + viewButton + '</div>';
}

function renderScrapeResult(summaries) {
  $('scrape-result-card').hidden = false;
  $('scrape-result').innerHTML = summaries.map(summaryCardHtml).join('');
}

function scrapePayload(includeOptions) {
  const maxItemsRaw = $('scrape-max-items').value.trim();
  const maxPagesRaw = $('scrape-max-pages').value.trim();
  const payload = {
    site: $('scrape-site').value,
    query: $('scrape-query').value.trim(),
    location: $('scrape-location').value.trim(),
    url: $('scrape-url').value.trim(),
    max_items: maxItemsRaw ? Number(maxItemsRaw) : 50,
    max_pages: maxPagesRaw ? Number(maxPagesRaw) : null,
  };
  if (includeOptions) {
    payload.impersonate = $('scrape-impersonate').value || null;
    payload.proxy = $('scrape-proxy').value.trim() || null;
    payload.save_session = $('scrape-save-session').checked;
  }
  return payload;
}

async function handleScrape(saveOnly) {
  const form = $('scrape-form');
  if (!form.reportValidity()) return;
  if (state.busy) return;
  const button = saveOnly ? $('save-query-btn') : $('scrape-submit');
  if (!saveOnly) {
    $('scrape-result-card').hidden = false;
    $('scrape-result').innerHTML = '<div class="info-box">Scraping… this can take a few seconds depending on the site and page limits.</div>';
  }
  await withBusy(button, saveOnly ? 'Saving…' : 'Scraping…', async () => {
    try {
      if (saveOnly) {
        const data = await api('/api/queries', { method: 'POST', body: scrapePayload(false) });
        $('scrape-result-card').hidden = false;
        $('scrape-result').innerHTML = '<div class="info-box">Query #' + esc(data.query.id) + ' saved ('
          + esc(data.query.site) + ': ' + esc(queryLabel(data.query)) + '). Press <strong>Scrape now</strong> to run it.</div>';
        toast('Saved query #' + data.query.id + '.', 'success');
      } else {
        const data = await api('/api/scrape', { method: 'POST', body: scrapePayload(true) });
        renderScrapeResult([data.summary]);
        toast('Scrape complete: ' + data.summary.listings + ' listing(s), ' + data.summary.new_listings + ' new.', 'success');
      }
      await refreshAll();
    } catch (err) {
      if (!saveOnly) {
        $('scrape-result-card').hidden = false;
        $('scrape-result').innerHTML = '<div class="error-box">' + esc(err.message) + '</div>';
      }
      toast(err.message, 'error');
      await refreshAll();
    }
  });
}

async function handleFilterSubmit(event) {
  event.preventDefault();
  const minRaw = $('filter-min-price').value.trim();
  const maxRaw = $('filter-max-price').value.trim();
  const minValue = minRaw === '' ? null : Number(minRaw);
  const maxValue = maxRaw === '' ? null : Number(maxRaw);
  if ((minValue !== null && Number.isNaN(minValue)) || (maxValue !== null && Number.isNaN(maxValue))) {
    toast('Prices must be numbers.', 'error');
    return;
  }
  if (minValue !== null && maxValue !== null && minValue > maxValue) {
    toast('Minimum price cannot be greater than maximum price.', 'error');
    return;
  }
  state.filters = {
    site: $('filter-site').value,
    queryId: $('filter-query').value,
    search: $('filter-search').value.trim(),
    minPrice: minRaw,
    maxPrice: maxRaw,
    limit: Number($('filter-limit').value) || 25,
    offset: 0,
  };
  try {
    await loadListings();
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function handleFilterReset() {
  $('listing-filters').reset();
  state.filters = { site: '', queryId: '', search: '', minPrice: '', maxPrice: '', limit: 25, offset: 0 };
  try {
    await loadListings();
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function handleViewQuery(queryId) {
  state.filters = {
    site: '',
    queryId: String(queryId),
    search: '',
    minPrice: '',
    maxPrice: '',
    limit: state.filters.limit || 25,
    offset: 0,
  };
  $('filter-search').value = '';
  $('filter-site').value = '';
  $('filter-query').value = String(queryId);
  $('filter-min-price').value = '';
  $('filter-max-price').value = '';
  showTab('listings');
  try {
    await loadListings();
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function handleRunActive() {
  if (state.busy) return;
  await withBusy($('run-active-btn'), 'Running…', async () => {
    const card = $('queries-result');
    try {
      const data = await api('/api/queries/run-active', { method: 'POST', body: {} });
      const summaries = data.summaries || [];
      card.hidden = false;
      if (!summaries.length) {
        card.innerHTML = '<div class="info-box">No active saved queries to run. Enable a query first.</div>';
        toast('No active saved queries.', 'info');
      } else {
        const errors = summaries.filter((summary) => summary.status === 'error').length;
        card.innerHTML = summaries.map(summaryCardHtml).join('');
        toast('Ran ' + summaries.length + ' query(s)' + (errors ? ' — ' + errors + ' failed' : '') + '.', errors ? 'error' : 'success');
      }
      await refreshAll();
    } catch (err) {
      toast(err.message, 'error');
      await refreshAll();
    }
  });
}

async function handleQueryAction(action, queryId, button) {
  if (action === 'delete' && !window.confirm('Delete saved query #' + queryId + '? Stored listings are kept.')) return;
  const labels = { run: 'Running…', enable: 'Enabling…', disable: 'Disabling…', delete: 'Deleting…' };
  await withBusy(button, labels[action] || 'Working…', async () => {
    try {
      if (action === 'delete') {
        await api('/api/queries/' + encodeURIComponent(queryId), { method: 'DELETE' });
        if (String(state.filters.queryId) === String(queryId)) {
          state.filters.queryId = '';
          state.filters.offset = 0;
          $('filter-query').value = '';
        }
        toast('Deleted query #' + queryId + '.', 'success');
      } else if (action === 'run') {
        const data = await api('/api/queries/' + encodeURIComponent(queryId) + '/run', { method: 'POST', body: {} });
        $('queries-result').hidden = false;
        $('queries-result').innerHTML = summaryCardHtml(data.summary);
        toast('Query #' + queryId + ': ' + data.summary.listings + ' listing(s), ' + data.summary.new_listings + ' new.', 'success');
      } else {
        const data = await api('/api/queries/' + encodeURIComponent(queryId) + '/' + action, { method: 'POST', body: {} });
        toast('Query #' + queryId + ' ' + (data.active ? 'enabled' : 'disabled') + '.', 'success');
      }
      await refreshAll();
    } catch (err) {
      toast(err.message, 'error');
      await refreshAll();
    }
  });
}

async function handleClearSession(site, button) {
  if (!window.confirm('Clear the saved cookie session for ' + site + '?')) return;
  await withBusy(button, 'Clearing…', async () => {
    try {
      const data = await api('/api/cookies/clear', { method: 'POST', body: { site } });
      toast(data.removed ? 'Cleared the saved session for ' + site + '.' : 'No session file exists for ' + site + '.', 'success');
      await refreshAll();
    } catch (err) {
      toast(err.message, 'error');
    }
  });
}

async function handleCookieImport(event) {
  event.preventDefault();
  if (state.busy) return;
  const text = $('cookie-text').value;
  if (!text.trim()) {
    toast('Paste cookie data or load a cookie file first.', 'error');
    return;
  }
  const payload = {
    site: $('cookie-site').value,
    text: text,
    domain: $('cookie-domain').value.trim() || null,
  };
  await withBusy($('cookie-submit'), 'Importing…', async () => {
    try {
      const data = await api('/api/cookies/import', { method: 'POST', body: payload });
      toast('Imported ' + data.cookies + ' cookie(s) for ' + data.site + ' (' + data.format + ').', 'success');
      $('cookie-text').value = '';
      $('cookie-file').value = '';
      $('cookie-domain').value = '';
      await refreshAll();
    } catch (err) {
      toast(err.message, 'error');
    }
  });
}

function handleCookieFile(event) {
  const input = event.target;
  const file = input.files && input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    $('cookie-text').value = String(reader.result || '');
    input.value = '';
    toast('Loaded ' + file.name + ' into the cookie box.', 'info');
  };
  reader.onerror = () => {
    toast('Could not read the selected file.', 'error');
  };
  reader.readAsText(file);
}

async function handleRefreshClick() {
  if (state.busy || state.refreshing) return;
  const button = $('refresh-btn');
  button.disabled = true;
  try {
    await refreshAll();
  } finally {
    button.disabled = false;
  }
}

async function handleExport(format) {
  if (state.busy) return;
  try {
    const params = currentListingParams();
    delete params.limit;
    delete params.offset;
    params.format = format;
    const response = await fetch('/api/listings/export' + buildQueryString(params));
    if (!response.ok) {
      const data = await response.json().catch(() => null);
      throw new Error(data && data.error ? data.error : 'Export failed (HTTP ' + response.status + ')');
    }
    const blob = await response.blob();
    const disposition = response.headers.get('content-disposition') || '';
    const match = disposition.match(/filename="([^"]+)"/);
    const filename = match ? match[1] : 'webscraper-listings.' + format;
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    toast('Exported ' + format.toUpperCase() + ' (' + fmtNumber(state.listings.total) + ' matching listing(s)).', 'success');
  } catch (err) {
    toast(err.message, 'error');
  }
}

function handleDocumentClick(event) {
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const goto = target.closest('[data-goto]');
  if (goto) {
    showTab(goto.dataset.goto);
    return;
  }
  const view = target.closest('[data-view-query]');
  if (view) {
    handleViewQuery(view.dataset.viewQuery);
    return;
  }
  const queryButton = target.closest('[data-query-action]');
  if (queryButton) {
    handleQueryAction(queryButton.dataset.queryAction, queryButton.dataset.id, queryButton);
    return;
  }
  const clearButton = target.closest('[data-clear-session]');
  if (clearButton) {
    handleClearSession(clearButton.dataset.clearSession, clearButton);
    return;
  }
  const exportButton = target.closest('.export-btn');
  if (exportButton) {
    handleExport(exportButton.dataset.format);
  }
}

function bindEvents() {
  document.querySelectorAll('.tab').forEach((button) => {
    button.addEventListener('click', () => showTab(button.dataset.tab));
  });
  $('refresh-btn').addEventListener('click', handleRefreshClick);
  $('refresh-runs-btn').addEventListener('click', handleRefreshClick);
  $('auto-refresh').addEventListener('change', () => {
    try {
      window.localStorage.setItem('webscraper-auto-refresh', $('auto-refresh').checked ? '1' : '0');
    } catch (err) {}
  });
  $('scrape-form').addEventListener('submit', (event) => {
    event.preventDefault();
    handleScrape(false);
  });
  $('save-query-btn').addEventListener('click', () => handleScrape(true));
  $('scrape-site').addEventListener('change', updateLocationHint);
  $('listing-filters').addEventListener('submit', handleFilterSubmit);
  $('filter-reset').addEventListener('click', handleFilterReset);
  $('prev-page').addEventListener('click', () => {
    if (state.filters.offset < state.filters.limit) return;
    state.filters.offset = Math.max(0, state.filters.offset - state.filters.limit);
    loadListings().catch((err) => toast(err.message, 'error'));
  });
  $('next-page').addEventListener('click', () => {
    if (state.listings.offset + state.listings.limit >= state.listings.total) return;
    state.filters.offset = state.listings.offset + state.listings.limit;
    loadListings().catch((err) => toast(err.message, 'error'));
  });
  $('run-active-btn').addEventListener('click', handleRunActive);
  $('cookie-form').addEventListener('submit', handleCookieImport);
  $('cookie-file').addEventListener('change', handleCookieFile);
  document.addEventListener('click', handleDocumentClick);
}

async function init() {
  bindEvents();
  showTab((window.location.hash || '#overview').replace(/^#/, ''));
  try {
    if (window.localStorage.getItem('webscraper-auto-refresh') === '0') {
      $('auto-refresh').checked = false;
    }
  } catch (err) {}
  try {
    await loadSites();
  } catch (err) {
    setBanner('Could not load the site list: ' + err.message);
  }
  await refreshAll();
  window.setInterval(() => {
    if ($('auto-refresh').checked && !state.busy && !state.refreshing && !document.hidden) refreshAll();
  }, REFRESH_MS);
}

document.addEventListener('DOMContentLoaded', init);
"""
