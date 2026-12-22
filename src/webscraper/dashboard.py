"""Backward-compatible aliases for the interactive local web UI."""

from __future__ import annotations

import logging
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from .webui import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    REFRESH_SECONDS,
    UIHandler,
    make_server as _make_server,
    render_ui_html,
)

DashboardHandler = UIHandler


def render_dashboard_html(db: Any = None, **kwargs: Any) -> str:
    return render_ui_html()


def make_server(
    db_path: str | Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    session_dir: Optional[str | Path] = None,
    logger: Optional[logging.Logger] = None,
) -> ThreadingHTTPServer:
    return _make_server(
        db_path,
        host=host,
        port=port,
        session_dir=session_dir,
        logger=logger,
    )


def serve_dashboard(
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
    log = logger or logging.getLogger("webscraper.dashboard")
    log.info("Dashboard listening on http://%s:%s/ (database: %s)", host, port, db_path)
    try:
        server.serve_forever()
    finally:
        server.server_close()
