"""Cookie file formats and session persistence helpers.

No browser automation is used: users authenticate in their own browser and
import the resulting cookies (Netscape cookies.txt, Playwright storage-state
JSON, JSON cookie lists, or a raw ``Cookie`` header).  Imported cookies are
stored in a small JSON storage-state file that is git-ignored by default.
"""

from __future__ import annotations

import http.cookiejar as cookiejar
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .exceptions import ConfigError, ValidationError

_COOKIE_FIELDS = ("name", "value", "domain", "path", "secure", "expires", "httpOnly", "sameSite")


def utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def cookie_to_record(cookie: cookiejar.Cookie) -> dict[str, Any]:
    """Convert a stdlib ``Cookie`` into a JSON-safe record."""
    rest = getattr(cookie, "_rest", {}) or {}
    lower_rest = {str(key).lower(): value for key, value in rest.items()}
    http_only = "httponly" in lower_rest or "http_only" in lower_rest
    same_site = lower_rest.get("samesite") or lower_rest.get("same_site")
    expires = cookie.expires
    return {
        "name": cookie.name,
        "value": cookie.value,
        "domain": cookie.domain or "",
        "path": cookie.path or "/",
        "secure": bool(cookie.secure),
        "expires": int(expires) if isinstance(expires, (int, float)) and expires > 0 else None,
        "httpOnly": http_only,
        "sameSite": str(same_site) if same_site is not None else None,
    }


def cookie_from_record(record: Mapping[str, Any]) -> cookiejar.Cookie:
    """Build a stdlib ``Cookie`` from a record (validates required fields)."""
    name = str(record.get("name") or "").strip()
    if not name:
        raise ValidationError("Cookie record is missing a name.")
    value = record.get("value")
    value = "" if value is None else str(value)
    domain = str(record.get("domain") or "").strip()
    path = str(record.get("path") or "/").strip() or "/"
    secure = bool(record.get("secure", False))
    expires_raw = record.get("expires")
    try:
        expires = int(expires_raw) if expires_raw not in (None, "") else None
    except (TypeError, ValueError):
        expires = None
    rest: dict[str, Any] = {}
    if record.get("httpOnly"):
        rest["HttpOnly"] = None
    if record.get("sameSite"):
        rest["SameSite"] = str(record["sameSite"])
    return cookiejar.Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=bool(domain),
        domain_initial_dot=domain.startswith("."),
        path=path,
        path_specified=True,
        secure=secure,
        expires=expires,
        discard=expires is None,
        comment=None,
        comment_url=None,
        rest=rest,
        rfc2109=False,
    )


def normalize_records(records: Iterable[Mapping[str, Any]], *, default_domain: str = "") -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in records:
        if not isinstance(item, Mapping):
            raise ValidationError("Each cookie must be a mapping/object.")
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        domain = str(item.get("domain") or default_domain or "").strip()
        record = {
            "name": name,
            "value": "" if item.get("value") is None else str(item.get("value")),
            "domain": domain,
            "path": str(item.get("path") or "/"),
            "secure": bool(item.get("secure", False)),
            "expires": item.get("expires"),
            "httpOnly": bool(item.get("httpOnly", False)),
            "sameSite": item.get("sameSite"),
        }
        cookie_from_record(record)
        cleaned.append(record)
    return cleaned


def _default_cookie_domain(base_url: str) -> str:
    from urllib.parse import urlsplit

    host = (urlsplit(base_url).hostname or "").strip().lower()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return f".{host}"


def parse_netscape_cookies(text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _include_sub, path, secure, expires, name, value = parts[:7]
        try:
            expires_int = int(float(expires)) if expires.strip() else None
        except ValueError:
            expires_int = None
        if expires_int is not None and expires_int <= 0:
            expires_int = None
        records.append(
            {
                "name": name.strip(),
                "value": value,
                "domain": domain.strip(),
                "path": path.strip() or "/",
                "secure": secure.strip().upper() == "TRUE",
                "expires": expires_int,
                "httpOnly": http_only,
                "sameSite": None,
            }
        )
    return normalize_records(records)


def parse_cookie_header(text: str, *, default_domain: str = "") -> list[dict[str, Any]]:
    line = text.strip()
    if line.lower().startswith("cookie:"):
        line = line.split(":", 1)[1]
    pairs: list[dict[str, Any]] = []
    for chunk in line.replace("\n", ";").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        name = name.strip()
        if not name:
            continue
        pairs.append({"name": name, "value": value.strip(), "domain": default_domain})
    if not pairs:
        raise ValidationError("Could not find any name=value cookie pairs in the file.")
    return normalize_records(pairs, default_domain=default_domain)


def parse_json_cookies(text: str, *, default_domain: str = "") -> list[dict[str, Any]]:
    data: Any
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"Invalid cookie JSON: {exc}") from exc

    if isinstance(data, Mapping) and isinstance(data.get("cookies"), list):
        items = data["cookies"]
    elif isinstance(data, list):
        items = data
    elif isinstance(data, Mapping):
        items = [
            {"name": str(key), "value": str(value), "domain": default_domain}
            for key, value in data.items()
        ]
    else:
        raise ValidationError("Cookie JSON must be an object, a list, or {'cookies': [...]}.")
    return normalize_records(items, default_domain=default_domain)


def parse_cookie_text(
    text: str, *, default_domain: str = "", cookie_domain: Optional[str] = None
) -> tuple[list[dict[str, Any]], str]:
    """Parse cookie text in any supported format; returns ``(records, format)``."""
    stripped = text.strip()
    if not stripped:
        raise ValidationError("Cookie file is empty.")
    domain = cookie_domain or default_domain
    if stripped[0] in "[{":
        return parse_json_cookies(stripped, default_domain=domain), "json"
    for line in stripped.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        if candidate.startswith("#HttpOnly_") or (
            "\t" in candidate and len(candidate.split("\t")) >= 7
        ):
            return parse_netscape_cookies(stripped), "netscape"
        if candidate.lower().startswith("cookie:") or (
            ";" in candidate and "=" in candidate
        ):
            return parse_cookie_header(stripped, default_domain=domain), "header"
        break
    return parse_cookie_header(stripped, default_domain=domain), "header"


def load_cookie_file(
    path: str | Path,
    *,
    base_url: str = "",
    cookie_domain: Optional[str] = None,
) -> tuple[list[dict[str, Any]], str]:
    cookie_path = Path(path)
    if not cookie_path.is_file():
        raise ValidationError(f"Cookie file not found: {cookie_path}")
    try:
        text = cookie_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ValidationError(f"Could not read cookie file {cookie_path}: {exc}") from exc
    default_domain = cookie_domain or _default_cookie_domain(base_url)
    return parse_cookie_text(text, default_domain=default_domain, cookie_domain=cookie_domain)


def load_session_file(path: str | Path) -> list[dict[str, Any]]:
    """Load cookies from our saved session file (or a Playwright storage state)."""
    session_path = Path(path)
    if not session_path.is_file() or session_path.stat().st_size == 0:
        return []
    text = session_path.read_text(encoding="utf-8", errors="replace")
    stripped = text.strip()
    if not stripped:
        return []
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        raise ConfigError(f"Session file {session_path} is not valid JSON.")
    if isinstance(data, Mapping) and isinstance(data.get("cookies"), list):
        items = data["cookies"]
    elif isinstance(data, list):
        items = data
    else:
        raise ConfigError(
            f"Session file {session_path} must contain a 'cookies' list."
        )
    return normalize_records(items)


def save_session_file(path: str | Path, records: Iterable[Mapping[str, Any]]) -> Path:
    target = Path(path)
    normalized = normalize_records(records)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"saved_at": utc_now_iso(), "cookies": normalized}
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def default_domain_for_base_url(base_url: str) -> str:
    return _default_cookie_domain(base_url)
