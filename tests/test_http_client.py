"""Tests for the curl_cffi-backed HTTP transport (using a fake session)."""

from __future__ import annotations

import http.cookiejar as cookiejar
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from webscraper import http_client as http_module
from webscraper.cookies import load_session_file, save_session_file
from webscraper.exceptions import ConfigError, DependencyError, NavigationError
from webscraper.http_client import (
    DEFAULT_IMPERSONATE,
    DEFAULT_TIMEOUT_S,
    HttpClient,
    HttpResponse,
    HttpSettings,
    build_http_client,
)


class FakeResponse:
    def __init__(
        self,
        url="https://example.com/final",
        status_code=200,
        text="<html>ok</html>",
        headers=None,
        history=None,
    ):
        self.url = url
        self.status_code = status_code
        self.text = text
        self.headers = headers if headers is not None else {"Content-Type": "text/html", "X-Test": "1"}
        self.history = history or []


class FakeSession:
    instances: list["FakeSession"] = []

    def __init__(self, *, impersonate=None):
        if impersonate == "invalid-profile":
            raise ValueError("unknown profile")
        self.impersonate = impersonate
        self.headers = {"User-Agent": "default"}
        self.cookies = SimpleNamespace(jar=cookiejar.CookieJar())
        self.calls: list[tuple[str, dict]] = []
        self.responses: list[object] = []
        self.closed = False
        FakeSession.instances.append(self)

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            return FakeResponse(url=url)
        result = self.responses.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def close(self):
        self.closed = True


def install_fake_curl(monkeypatch):
    FakeSession.instances.clear()
    fake_requests = SimpleNamespace(Session=FakeSession)
    monkeypatch.setattr(http_module, "CURL_CFFI_AVAILABLE", True)
    monkeypatch.setattr(http_module, "curl_requests", fake_requests)
    return fake_requests


def make_cookie(name="sid", value="abc", domain=".example.com") -> cookiejar.Cookie:
    return cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=True,
        expires=1893456000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": None},
        rfc2109=False,
    )


def test_http_settings_defaults_and_frozen():
    settings = HttpSettings()
    assert settings.impersonate is None
    assert settings.timeout_s is None
    assert settings.proxy is None
    assert settings.save_session is True
    with pytest.raises(Exception):
        settings.proxy = "http://proxy"  # type: ignore[misc]


def test_http_response_ok():
    assert HttpResponse("u", 200, "x").ok is True
    assert HttpResponse("u", 299, "x").ok is True
    assert HttpResponse("u", 300, "x").ok is False
    assert HttpResponse("u", 404, "x").ok is False


def test_missing_curl_cffi_raises_dependency_error(monkeypatch):
    monkeypatch.setattr(http_module, "CURL_CFFI_AVAILABLE", False)
    monkeypatch.setattr(http_module, "curl_requests", None)
    with pytest.raises(DependencyError, match="curl_cffi is not installed"):
        HttpClient()


def test_constructor_headers_impersonate_and_defaults(monkeypatch):
    install_fake_curl(monkeypatch)
    client = HttpClient(impersonate="firefox", timeout_s=12, proxy="http://p:8080", headers={"A": 1})
    assert FakeSession.instances[0].impersonate == "firefox"
    assert FakeSession.instances[0].headers == {"User-Agent": "default", "A": "1"}
    assert client.impersonate == "firefox"
    assert client.timeout_s == 12.0
    assert client.proxy == "http://p:8080"
    assert client.session_file is None

    default_client = HttpClient(impersonate="")
    assert default_client.impersonate == DEFAULT_IMPERSONATE
    assert default_client.timeout_s == DEFAULT_TIMEOUT_S
    assert default_client.proxy is None
    assert default_client.logger.name == "webscraper.http"


def test_constructor_invalid_impersonation(monkeypatch):
    install_fake_curl(monkeypatch)
    with pytest.raises(ConfigError, match="Invalid HTTP impersonation profile"):
        HttpClient(impersonate="invalid-profile")


def test_fetch_once_builds_request_and_normalizes_response(monkeypatch):
    install_fake_curl(monkeypatch)
    client = HttpClient(timeout_s=5, proxy="socks5://localhost:9050")
    session = FakeSession.instances[0]
    session.responses.append(
        FakeResponse(
            url="https://www.example.com/final",
            status_code=201,
            text="body",
            headers={"Content-Type": "text/html", "X-Upper": "Yes"},
            history=[SimpleNamespace(url="https://example.com/start")],
        )
    )
    response = client.fetch("https://example.com/start", referer="https://example.com/")
    assert response.url == "https://www.example.com/final"
    assert response.status_code == 201
    assert response.text == "body"
    assert response.headers == {"content-type": "text/html", "x-upper": "Yes"}
    assert response.history_urls == ("https://example.com/start",)
    assert session.calls == [
        (
            "https://example.com/start",
            {
                "timeout": 5.0,
                "allow_redirects": True,
                "referer": "https://example.com/",
                "proxy": "socks5://localhost:9050",
            },
        )
    ]


def test_fetch_once_handles_missing_response_attributes(monkeypatch):
    install_fake_curl(monkeypatch)
    client = HttpClient()
    session = FakeSession.instances[0]

    class Bare:
        url = None
        status_code = None
        text = None
        headers = None
        history = None

    session.responses.append(Bare())
    response = client.fetch("https://example.com/x")
    assert response.url == "https://example.com/x"
    assert response.status_code == 0
    assert response.text == ""
    assert response.headers == {}
    assert response.history_urls == ()

    session.responses.append(FakeResponse(url="u", history=None))
    session.responses[-1].headers = ["not-a-dict"]
    response = client.fetch("https://example.com/y")
    assert response.headers == {}


def test_fetch_wraps_transport_errors(monkeypatch):
    install_fake_curl(monkeypatch)
    client = HttpClient()
    FakeSession.instances[0].responses.append(RuntimeError("boom"))
    with pytest.raises(NavigationError, match="HTTP request failed for https://example.com/x: boom"):
        client.fetch("https://example.com/x")


def test_warmup_once_per_host_and_fetch_integration(monkeypatch):
    install_fake_curl(monkeypatch)
    client = HttpClient()
    session = FakeSession.instances[0]
    session.responses.extend(
        [
            FakeResponse(url="https://example.com/", status_code=200),
            FakeResponse(url="https://example.com/search?q=1", status_code=200),
            FakeResponse(url="https://example.com/search?q=2", status_code=200),
            FakeResponse(url="https://other.example/x", status_code=500),
        ]
    )
    response = client.fetch(
        "https://example.com/search?q=1", warmup_url="https://example.com/"
    )
    assert response.ok is True
    assert [call[0] for call in session.calls] == [
        "https://example.com/",
        "https://example.com/search?q=1",
    ]
    # Second fetch on the same host does not warm up again.
    client.fetch("https://example.com/search?q=2", warmup_url="https://example.com/")
    assert [call[0] for call in session.calls] == [
        "https://example.com/",
        "https://example.com/search?q=1",
        "https://example.com/search?q=2",
    ]
    # A different host warms up independently; non-2xx returns False.
    assert client.warmup("https://other.example/x") is False
    assert len(session.calls) == 4
    assert client.warmup("https://other.example/x") is False
    assert len(session.calls) == 4
    assert client.warmup("not-a-url") is False


def test_warmup_swallows_errors(monkeypatch):
    install_fake_curl(monkeypatch)
    client = HttpClient()
    FakeSession.instances[0].responses.append(RuntimeError("dns"))
    assert client.warmup("https://broken.example/") is False
    assert client.warmup("https://broken.example/") is False


def test_cookie_records_set_save_load_and_close(monkeypatch, tmp_path: Path):
    install_fake_curl(monkeypatch)
    session_path = tmp_path / "session.json"
    save_session_file(
        session_path,
        [
            {
                "name": "sid",
                "value": "one",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
                "expires": 1893456000,
            }
        ],
    )
    client = HttpClient(session_file=session_path)
    session = FakeSession.instances[0]
    assert client.session_file == session_path
    assert [record["name"] for record in client.cookie_records()] == ["sid"]

    applied = client.set_cookies(
        [
            {"name": "extra", "value": "two", "domain": ".example.com", "path": "/"},
            {"name": "", "value": "invalid"},
        ]
    )
    assert applied == 1
    names = {record["name"] for record in client.cookie_records()}
    assert names == {"sid", "extra"}

    copy_path = tmp_path / "copy.json"
    client.save_cookies(copy_path)
    saved = load_session_file(copy_path)
    assert {record["name"] for record in saved} == {"sid", "extra"}

    client.close()
    assert session.closed is True
    session.close = lambda: (_ for _ in ()).throw(RuntimeError("already closed"))
    client.close()


def test_load_cookies_warns_on_bad_session(monkeypatch, tmp_path: Path, caplog):
    install_fake_curl(monkeypatch)
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    caplog.set_level(logging.WARNING, logger="webscraper.http")
    client = HttpClient(session_file=bad)
    assert client.cookie_records() == []
    assert "Could not load saved session" in caplog.text
    assert client.load_cookies(tmp_path / "missing.json") == 0


def test_cookie_records_handles_broken_jar(monkeypatch):
    install_fake_curl(monkeypatch)
    client = HttpClient()
    session = FakeSession.instances[0]
    session.cookies = SimpleNamespace(jar="not-iterable")
    assert client.cookie_records() == []


def test_build_http_client_applies_settings(monkeypatch):
    install_fake_curl(monkeypatch)
    client = build_http_client(
        impersonate="safari",
        timeout_s=20,
        headers={"X-Test": "yes"},
        settings=HttpSettings(impersonate="firefox", timeout_s=7.5, proxy="http://p:1"),
    )
    session = FakeSession.instances[0]
    assert session.impersonate == "firefox"
    assert session.headers["X-Test"] == "yes"
    assert client.timeout_s == 7.5
    assert client.proxy == "http://p:1"

    fallback = build_http_client(impersonate="safari", timeout_s=20, settings=HttpSettings())
    assert fallback.impersonate == "safari"
    assert fallback.timeout_s == 20.0
    assert fallback.proxy is None

    default = build_http_client()
    assert default.impersonate == DEFAULT_IMPERSONATE
    assert default.timeout_s == DEFAULT_TIMEOUT_S


def test_real_curl_cffi_session_can_be_created_and_closed():
    if not http_module.CURL_CFFI_AVAILABLE:
        pytest.skip("curl_cffi not installed")
    client = HttpClient(impersonate="chrome", timeout_s=1)
    try:
        assert client.impersonate == "chrome"
        records = client.cookie_records()
        assert isinstance(records, list)
    finally:
        client.close()
