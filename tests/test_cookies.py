"""Tests for cookie parsing and session persistence helpers."""

from __future__ import annotations

import http.cookiejar as cookiejar
import json
import os
import stat
from pathlib import Path

import pytest

from webscraper.cookies import (
    cookie_from_record,
    cookie_to_record,
    default_domain_for_base_url,
    load_cookie_file,
    load_session_file,
    normalize_records,
    parse_cookie_header,
    parse_cookie_text,
    parse_json_cookies,
    parse_netscape_cookies,
    save_session_file,
)
from webscraper.exceptions import ConfigError, ValidationError


def make_cookie(**overrides) -> cookiejar.Cookie:
    data = dict(
        version=0,
        name="c_user",
        value="123",
        port=None,
        port_specified=False,
        domain=".facebook.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=1893456000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": None, "SameSite": "Lax"},
        rfc2109=False,
    )
    data.update(overrides)
    return cookiejar.Cookie(**data)


def test_cookie_to_record_and_back_roundtrip():
    record = cookie_to_record(make_cookie())
    assert record == {
        "name": "c_user",
        "value": "123",
        "domain": ".facebook.com",
        "path": "/",
        "secure": True,
        "expires": 1893456000,
        "httpOnly": True,
        "sameSite": "Lax",
    }
    restored = cookie_from_record(record)
    assert restored.name == "c_user"
    assert restored.value == "123"
    assert restored.domain == ".facebook.com"
    assert restored.domain_specified is True
    assert restored.domain_initial_dot is True
    assert restored.path == "/"
    assert restored.secure is True
    assert restored.expires == 1893456000
    assert restored.discard is False
    assert restored._rest["HttpOnly"] is None
    assert restored._rest["SameSite"] == "Lax"


def test_cookie_to_record_handles_lowercase_rest_and_session_cookie():
    cookie = make_cookie(
        expires=None, rest={"httponly": None, "same_site": "Strict"}, secure=False
    )
    record = cookie_to_record(cookie)
    assert record["httpOnly"] is True
    assert record["sameSite"] == "Strict"
    assert record["expires"] is None

    restored = cookie_from_record({**record, "expires": "1893456000"})
    assert restored.expires == 1893456000
    assert restored.discard is False

    restored_bad = cookie_from_record({**record, "expires": "nope"})
    assert restored_bad.expires is None
    assert restored_bad.discard is True


def test_cookie_from_record_validates_name():
    with pytest.raises(ValidationError, match="missing a name"):
        cookie_from_record({"value": "x"})
    cookie = cookie_from_record({"name": "a", "value": None})
    assert cookie.value == ""
    assert cookie.domain == ""
    assert cookie.path == "/"
    assert cookie.domain_specified is False


def test_normalize_records():
    records = normalize_records(
        [
            {"name": "a", "value": 1},
            {"name": "", "value": "skip"},
            {"name": "b", "value": "2", "domain": ".x.com", "path": "", "secure": 1},
        ],
        default_domain=".default.com",
    )
    assert [record["name"] for record in records] == ["a", "b"]
    assert records[0]["value"] == "1"
    assert records[0]["domain"] == ".default.com"
    assert records[0]["path"] == "/"
    assert records[0]["secure"] is False
    assert records[0]["httpOnly"] is False
    assert records[1]["domain"] == ".x.com"
    assert records[1]["secure"] is True

    with pytest.raises(ValidationError, match="mapping/object"):
        normalize_records(["not-a-mapping"])


def test_parse_netscape_cookies():
    text = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            "# comment",
            "",
            "#HttpOnly_.facebook.com\tTRUE\t/\tTRUE\t1893456000\tc_user\t123",
            ".facebook.com\tTRUE\t/\tFALSE\t0\txs\tabc",
            "malformed line",
            ".facebook.com\tTRUE\t/\tFALSE\t\tfr\txyz",
        ]
    )
    records = parse_netscape_cookies(text)
    assert len(records) == 3
    first = records[0]
    assert first["name"] == "c_user"
    assert first["domain"] == ".facebook.com"
    assert first["path"] == "/"
    assert first["secure"] is True
    assert first["expires"] == 1893456000
    assert first["httpOnly"] is True
    assert records[1]["name"] == "xs"
    assert records[1]["expires"] is None
    assert records[1]["secure"] is False
    assert records[2]["name"] == "fr"
    assert records[2]["expires"] is None


def test_parse_cookie_header():
    records = parse_cookie_header(
        "Cookie: c_user=123; xs=abc=def; empty=; broken\n", default_domain=".facebook.com"
    )
    assert [(r["name"], r["value"]) for r in records] == [
        ("c_user", "123"),
        ("xs", "abc=def"),
        ("empty", ""),
    ]
    assert all(r["domain"] == ".facebook.com" for r in records)
    assert all(r["path"] == "/" for r in records)

    multiline = parse_cookie_header("a=1\nb=2", default_domain=".x.com")
    assert [r["name"] for r in multiline] == ["a", "b"]

    with pytest.raises(ValidationError, match="name=value"):
        parse_cookie_header("Cookie: nothing-useful")


def test_parse_json_cookies_supported_shapes():
    storage = {
        "cookies": [
            {
                "name": "c_user",
                "value": "1",
                "domain": ".facebook.com",
                "path": "/",
                "expires": 1893456000,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            },
            {"name": "xs", "value": "2", "domain": ".facebook.com"},
        ]
    }
    records = parse_json_cookies(json.dumps(storage))
    assert [r["name"] for r in records] == ["c_user", "xs"]
    assert records[0]["httpOnly"] is True
    assert records[1]["expires"] is None

    as_list = parse_json_cookies(json.dumps([{"name": "a", "value": "b"}]), default_domain=".d.com")
    assert as_list[0]["domain"] == ".d.com"

    as_dict = parse_json_cookies(json.dumps({"a": 1, "b": "two"}), default_domain=".d.com")
    assert [(r["name"], r["value"], r["domain"]) for r in as_dict] == [
        ("a", "1", ".d.com"),
        ("b", "two", ".d.com"),
    ]

    with pytest.raises(ValidationError, match="Invalid cookie JSON"):
        parse_json_cookies("{bad")
    with pytest.raises(ValidationError, match="must be an object"):
        parse_json_cookies("123")


def test_parse_cookie_text_autodetects_formats():
    records, fmt = parse_cookie_text("a=1; b=2", default_domain=".x.com")
    assert fmt == "header"
    assert [r["name"] for r in records] == ["a", "b"]

    netscape = ".x.com\tTRUE\t/\tFALSE\t0\ta\t1\n"
    records, fmt = parse_cookie_text(netscape)
    assert fmt == "netscape"
    assert records[0]["domain"] == ".x.com"

    records, fmt = parse_cookie_text('{"cookies": [{"name": "a", "value": "1"}]}')
    assert fmt == "json"
    assert records[0]["name"] == "a"

    with pytest.raises(ValidationError, match="empty"):
        parse_cookie_text("   \n")


def test_load_cookie_file(tmp_path: Path):
    path = tmp_path / "header.txt"
    path.write_text("Cookie: a=1; b=2\n", encoding="utf-8")
    records, fmt = load_cookie_file(path, base_url="https://www.ebay.ca/")
    assert fmt == "header"
    assert all(r["domain"] == ".ebay.ca" for r in records)

    explicit, _ = load_cookie_file(path, base_url="https://www.ebay.ca/", cookie_domain=".custom.ca")
    assert all(r["domain"] == ".custom.ca" for r in explicit)

    with pytest.raises(ValidationError, match="not found"):
        load_cookie_file(tmp_path / "missing.txt")


def test_default_domain_for_base_url():
    assert default_domain_for_base_url("https://www.facebook.com/marketplace") == ".facebook.com"
    assert default_domain_for_base_url("https://sfbay.craigslist.org/search") == ".sfbay.craigslist.org"
    assert default_domain_for_base_url("") == ""


def test_save_and_load_session_file(tmp_path: Path):
    target = tmp_path / "nested" / "session.json"
    records = [
        {
            "name": "c_user",
            "value": "123",
            "domain": ".facebook.com",
            "path": "/",
            "secure": True,
            "expires": 1893456000,
            "httpOnly": True,
            "sameSite": "Lax",
        }
    ]
    written = save_session_file(target, records)
    assert written == target
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["cookies"] == records
    assert payload["saved_at"].endswith("Z")
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert load_session_file(target) == records


def test_load_session_file_edge_cases(tmp_path: Path):
    assert load_session_file(tmp_path / "missing.json") == []
    empty = tmp_path / "empty.json"
    empty.write_text("   ", encoding="utf-8")
    assert load_session_file(empty) == []

    as_list = tmp_path / "list.json"
    as_list.write_text(json.dumps([{"name": "a", "value": "1", "domain": ".x.com"}]), encoding="utf-8")
    assert load_session_file(as_list)[0]["name"] == "a"

    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_session_file(bad)

    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"not_cookies": []}), encoding="utf-8")
    with pytest.raises(ConfigError, match="'cookies' list"):
        load_session_file(wrong)
