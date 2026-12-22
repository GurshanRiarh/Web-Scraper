"""Tests for JSON, JSONL and CSV exporters."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from webscraper.exceptions import ExportError
from webscraper.exporters import (
    FORMATS,
    export_result,
    write_csv,
    write_json,
    write_jsonl,
    write_listings,
)
from webscraper.models import Listing, ScrapeRequest, ScrapeResult


def sample_listings() -> list[Listing]:
    return [
        Listing(
            site="ebay",
            title="Trek Domane SL5",
            url="https://www.ebay.com/itm/1",
            price=1250.0,
            currency="USD",
            price_raw="US $1,250.00",
            location="Toronto, ON",
            image="https://example.com/1.jpg",
            listed_at="2d left",
            listing_id="1",
            extra={"condition": "used"},
        ),
        Listing(
            site="ebay",
            title="Giant Escape 3",
            url="https://www.ebay.com/itm/2",
            price=12.5,
            currency="USD",
            location="Vancouver, BC",
        ),
    ]


def sample_result() -> ScrapeResult:
    request = ScrapeRequest(site="ebay", query="bike", max_items=5)
    return ScrapeResult(
        site="ebay",
        request=request,
        listings=sample_listings(),
        start_url="https://www.ebay.com/sch/i.html?_nkw=bike",
        final_url="https://www.ebay.com/sch/i.html?_nkw=bike&_pgn=2",
        pages_visited=2,
        warnings=["sample warning"],
        duration_seconds=3.5,
    )


def test_write_json_array(tmp_path: Path):
    path = tmp_path / "out.json"
    write_json(sample_listings(), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, list)
    assert len(payload) == 2
    assert payload[0]["title"] == "Trek Domane SL5"
    assert payload[0]["price"] == 1250.0
    assert payload[0]["extra"] == {"condition": "used"}
    assert payload[1]["price"] == 12.5


def test_write_json_envelope_with_metadata(tmp_path: Path):
    path = tmp_path / "out.json"
    write_listings(sample_listings(), path, "json", metadata={"site": "ebay"})
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["metadata"] == {"site": "ebay"}
    assert payload["count"] == 2
    assert len(payload["listings"]) == 2


def test_write_jsonl(tmp_path: Path):
    path = tmp_path / "out.jsonl"
    write_jsonl(sample_listings(), path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["title"] == "Trek Domane SL5"
    assert json.loads(lines[1])["title"] == "Giant Escape 3"


def test_write_jsonl_empty(tmp_path: Path):
    path = tmp_path / "empty.jsonl"
    write_jsonl([], path)
    assert path.read_text(encoding="utf-8") == ""


def test_write_csv(tmp_path: Path):
    path = tmp_path / "out.csv"
    write_csv(sample_listings(), path)
    with path.open(encoding="utf-8", newline="") as handle:
        header = next(csv.reader(handle))
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert header == list(Listing.csv_fields())
    assert "extra" in header
    assert len(rows) == 2
    assert rows[0]["title"] == "Trek Domane SL5"
    assert rows[0]["price"] == "1250"
    assert rows[0]["currency"] == "USD"
    assert rows[0]["location"] == "Toronto, ON"
    assert rows[0]["extra"] == '{"condition": "used"}'
    assert rows[1]["price"] == "12.5"
    assert rows[1]["location"] == "Vancouver, BC"
    assert rows[1]["extra"] == ""


def test_write_csv_empty(tmp_path: Path):
    path = tmp_path / "empty.csv"
    write_csv([], path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].split(",") == list(Listing.csv_fields())


def test_write_listings_creates_parent_directories_and_overwrites(tmp_path: Path):
    target = tmp_path / "nested" / "deeper" / "out.json"
    write_listings(sample_listings(), target, "json")
    assert target.is_file()
    write_listings([], target, "json")
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload == []
    assert sorted(p.name for p in target.parent.iterdir()) == ["out.json"]


def test_unsupported_format_raises(tmp_path: Path):
    with pytest.raises(ExportError, match="Unsupported export format"):
        write_listings(sample_listings(), tmp_path / "x.xml", "xml")


def test_export_result_multiple_formats(tmp_path: Path):
    result = sample_result()
    paths = export_result(result, ["json", "csv", "jsonl", "json"], tmp_path, stem="run")
    assert [path.name for path in paths] == ["run.json", "run.csv", "run.jsonl"]
    assert all(path.is_file() for path in paths)

    payload = json.loads(paths[0].read_text(encoding="utf-8"))
    assert payload["count"] == 2
    assert payload["metadata"]["site"] == "ebay"
    assert payload["metadata"]["pages_visited"] == 2
    assert payload["metadata"]["warnings"] == ["sample warning"]
    assert "listings" not in payload["metadata"]
    assert len(payload["listings"]) == 2

    csv_lines = paths[1].read_text(encoding="utf-8").splitlines()
    assert len(csv_lines) == 3
    jsonl_lines = paths[2].read_text(encoding="utf-8").splitlines()
    assert len(jsonl_lines) == 2


def test_export_result_default_stem_contains_site(tmp_path: Path):
    paths = export_result(sample_result(), ["json"], tmp_path)
    assert len(paths) == 1
    assert paths[0].name.startswith("ebay_")
    assert paths[0].suffix == ".json"


def test_export_result_rejects_bad_or_empty_formats(tmp_path: Path):
    with pytest.raises(ExportError, match="Unsupported export format"):
        export_result(sample_result(), ["xml"], tmp_path)
    with pytest.raises(ExportError, match="At least one"):
        export_result(sample_result(), [], tmp_path)


def test_formats_constant():
    assert FORMATS == ("json", "csv", "jsonl")
