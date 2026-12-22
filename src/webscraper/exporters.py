"""Export listings to JSON, JSONL and CSV with atomic file writes."""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from .exceptions import ExportError
from .models import Listing, ScrapeResult

FORMATS: tuple[str, ...] = ("json", "csv", "jsonl")


def _atomic_write_text(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
    except OSError as exc:
        raise ExportError(f"Could not prepare output file {path}: {exc}") from exc

    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except Exception as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        if isinstance(exc, ExportError):
            raise
        raise ExportError(f"Could not write output file {path}: {exc}") from exc


def write_json(
    listings: Sequence[Listing],
    path: str | Path,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Write a JSON array, or an envelope with metadata when provided."""
    target = Path(path)
    records = [listing.to_dict() for listing in listings]
    if metadata is not None:
        payload: Any = {
            "metadata": dict(metadata),
            "count": len(records),
            "listings": records,
        }
    else:
        payload = records
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(target, text)
    return target


def write_jsonl(listings: Sequence[Listing], path: str | Path) -> Path:
    """Write one JSON object per line."""
    target = Path(path)
    lines = [json.dumps(listing.to_dict(), ensure_ascii=False) for listing in listings]
    text = "\n".join(lines) + ("\n" if lines else "")
    _atomic_write_text(target, text)
    return target


def write_csv(listings: Sequence[Listing], path: str | Path) -> Path:
    """Write a flat CSV with a stable column order."""
    target = Path(path)
    buffer = io.StringIO()
    fieldnames = list(Listing.csv_fields())
    writer = csv.DictWriter(
        buffer, fieldnames=fieldnames, lineterminator="\n", extrasaction="ignore"
    )
    writer.writeheader()
    for listing in listings:
        writer.writerow(listing.to_csv_row())
    _atomic_write_text(target, buffer.getvalue())
    return target


def write_listings(
    listings: Sequence[Listing],
    path: str | Path,
    fmt: str,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Dispatch to the writer for ``fmt`` (``json``, ``jsonl`` or ``csv``)."""
    normalized = fmt.lower().strip()
    if normalized == "json":
        return write_json(listings, path, metadata=metadata)
    if normalized == "jsonl":
        return write_jsonl(listings, path)
    if normalized == "csv":
        return write_csv(listings, path)
    raise ExportError(f"Unsupported export format {fmt!r}. Choose from: {', '.join(FORMATS)}.")


def _result_metadata(result: ScrapeResult) -> dict[str, Any]:
    data = result.to_dict()
    data.pop("listings", None)
    return data


def export_result(
    result: ScrapeResult,
    formats: Sequence[str],
    output_dir: str | Path,
    *,
    stem: Optional[str] = None,
) -> list[Path]:
    """Export a scrape result in every requested format. Returns written paths."""
    normalized: list[str] = []
    for fmt in formats:
        candidate = fmt.lower().strip()
        if candidate not in FORMATS:
            raise ExportError(
                f"Unsupported export format {fmt!r}. Choose from: {', '.join(FORMATS)}."
            )
        if candidate not in normalized:
            normalized.append(candidate)
    if not normalized:
        raise ExportError("At least one export format is required.")

    output_path = Path(output_dir)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    file_stem = stem or f"{result.site}_{timestamp}"
    metadata = _result_metadata(result)

    written: list[Path] = []
    for fmt in normalized:
        extension = "jsonl" if fmt == "jsonl" else fmt
        target = output_path / f"{file_stem}.{extension}"
        written.append(write_listings(result.listings, target, fmt, metadata=metadata))
    return written
