"""Tests for site adapters, URL building, pagination helpers and registry."""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from webscraper.config import (
    ThrottleConfig,
    load_builtin_config,
    load_site_config,
)
from webscraper.exceptions import ConfigError, ValidationError
from webscraper.http_client import HttpSettings
from webscraper.models import Listing, ScrapeRequest
from webscraper.sites import (
    CraigslistScraper,
    EbayScraper,
    FacebookMarketplaceScraper,
    available_site_keys,
    available_sites,
    canonical_site_name,
    create_scraper,
    describe_sites,
    resolve_site_class,
)


def query_params(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query, keep_blank_values=True)


def test_registry_resolves_names_and_aliases():
    assert available_sites() == ["craigslist", "ebay", "facebook_marketplace"]
    assert resolve_site_class("facebook").site_name == "facebook_marketplace"
    assert resolve_site_class("FB").site_name == "facebook_marketplace"
    assert resolve_site_class("marketplace").site_name == "facebook_marketplace"
    assert resolve_site_class("facebook-marketplace").site_name == "facebook_marketplace"
    assert resolve_site_class("eBay").site_name == "ebay"
    assert resolve_site_class("e_bay").site_name == "ebay"
    assert resolve_site_class("cl").site_name == "craigslist"
    assert canonical_site_name("fb") == "facebook_marketplace"
    assert "facebook" in available_site_keys()
    assert "cl" in available_site_keys()


def test_registry_unknown_site_raises():
    with pytest.raises(ConfigError, match="Unknown site"):
        resolve_site_class("kijiji")


def test_describe_sites():
    infos = describe_sites()
    by_site = {info["site"]: info for info in infos}
    assert set(by_site) == {"craigslist", "ebay", "facebook_marketplace"}
    for info in infos:
        assert info["error"] is None
        assert Path(info["config"]).is_file()
    assert by_site["facebook_marketplace"]["requires_login"] is False
    assert by_site["facebook_marketplace"]["strategy"] == "none"
    assert by_site["facebook_marketplace"]["impersonate"] == "chrome"
    assert by_site["facebook_marketplace"]["base_url"] == "https://www.facebook.com"
    assert by_site["ebay"]["requires_login"] is False
    assert by_site["ebay"]["strategy"] == "url"
    assert by_site["ebay"]["impersonate"] == "firefox"
    assert by_site["ebay"]["base_url"] == "https://www.ebay.ca"
    assert by_site["craigslist"]["aliases"] == ["cl"]
    assert by_site["craigslist"]["strategy"] == "url"


def test_create_scraper_returns_adapter():
    fb = create_scraper("fb")
    assert isinstance(fb, FacebookMarketplaceScraper)
    assert fb.config.site == "facebook_marketplace"

    ebay = create_scraper("ebay")
    assert isinstance(ebay, EbayScraper)

    craigslist = create_scraper("craigslist")
    assert isinstance(craigslist, CraigslistScraper)


def test_create_scraper_with_custom_config(tmp_path: Path):
    path = tmp_path / "ebay_custom.yaml"
    path.write_text(
        """
site: ebay
display_name: Custom eBay
base_url: https://www.ebay.com
search_url_template: "https://www.ebay.com/sch/i.html?_nkw={query}"
extract:
  card:
    selectors: ["li.custom"]
    fields:
      title: ".custom-title"
""",
        encoding="utf-8",
    )
    adapter = create_scraper("ebay", config_path=path)
    assert adapter.config.display_name == "Custom eBay"
    assert adapter.config.card.selectors == ("li.custom",)

    with pytest.raises(ConfigError, match="does not match adapter"):
        create_scraper("ebay", config_path=_write_config(tmp_path / "fb.yaml", "facebook_marketplace"))
    with pytest.raises(ConfigError, match="not both"):
        create_scraper("ebay", config=load_builtin_config("ebay"), config_path=path)


def _write_config(path: Path, site: str) -> Path:
    path.write_text(
        f"""
site: {site}
display_name: Test
base_url: https://example.com
search_url_template: "https://example.com/search?q={{query}}"
extract:
  card:
    selectors: ["li.card"]
    fields:
      title: ".title"
""",
        encoding="utf-8",
    )
    return path


def test_facebook_build_search_url():
    adapter = create_scraper("facebook_marketplace")
    assert adapter.build_search_url("road bike", "Toronto") == (
        "https://www.facebook.com/marketplace/toronto/search?query=road+bike"
    )
    assert adapter.build_search_url("bike", "New York") == (
        "https://www.facebook.com/marketplace/new-york/search?query=bike"
    )
    with pytest.raises(ValidationError, match="requires --location"):
        adapter.build_search_url("bike")
    with pytest.raises(ValidationError, match="region slug"):
        adapter.build_search_url("bike", "!!!")
    with pytest.raises(ValidationError, match="--query is required"):
        adapter.build_search_url("   ", "toronto")


def test_ebay_build_search_url():
    adapter = create_scraper("ebay")
    assert adapter.build_search_url("road bike") == (
        "https://www.ebay.ca/sch/i.html?_nkw=road+bike&_ipg=60"
    )
    with_location = adapter.build_search_url("bike", "M5V 2T6")
    assert with_location == "https://www.ebay.ca/sch/i.html?_nkw=bike&_ipg=60&_stpos=M5V+2T6"
    params = query_params(with_location)
    assert params["_nkw"] == ["bike"]
    assert params["_ipg"] == ["60"]
    assert params["_stpos"] == ["M5V 2T6"]
    with pytest.raises(ValidationError, match="--query is required"):
        adapter.build_search_url("")


def test_craigslist_build_search_url():
    adapter = create_scraper("craigslist")
    assert adapter.build_search_url("road bike", "SFBay") == (
        "https://sfbay.craigslist.org/search/sss?query=road+bike"
    )
    assert adapter.build_search_url("bike", "New York") == (
        "https://new-york.craigslist.org/search/sss?query=bike"
    )
    with pytest.raises(ValidationError, match="requires --location"):
        adapter.build_search_url("bike")
    with pytest.raises(ValidationError, match="Invalid Craigslist region"):
        adapter.build_search_url("bike", "???")
    with pytest.raises(ValidationError, match="--query is required"):
        adapter.build_search_url("", "sfbay")


def test_resolve_start_url_prefers_direct_url():
    adapter = create_scraper("ebay")
    request = ScrapeRequest(site="ebay", url="https://www.ebay.com/sch/i.html?_nkw=bike")
    assert adapter.resolve_start_url(request) == "https://www.ebay.com/sch/i.html?_nkw=bike"
    with pytest.raises(ValidationError, match="must start with http"):
        adapter.resolve_start_url(ScrapeRequest(site="ebay", url="ftp://example.com"))


def test_ebay_next_page_url_preserves_other_params():
    adapter = create_scraper("ebay")
    current = "https://www.ebay.ca/sch/i.html?_nkw=bike&_ipg=60&_stpos=M5V"
    next_url = adapter.next_page_url(current, 2)
    assert next_url is not None
    params = query_params(next_url)
    assert params["_pgn"] == ["2"]
    assert params["_nkw"] == ["bike"]
    assert params["_ipg"] == ["60"]
    assert params["_stpos"] == ["M5V"]

    third = adapter.next_page_url(current + "&_pgn=2", 3)
    assert third is not None
    assert query_params(third)["_pgn"] == ["3"]
    assert len(query_params(third)["_pgn"]) == 1


def test_craigslist_next_page_url_offsets():
    adapter = create_scraper("craigslist")
    current = "https://sfbay.craigslist.org/search/sss?query=bike"
    second = adapter.next_page_url(current, 2)
    third = adapter.next_page_url(current, 3)
    assert second is not None and third is not None
    assert query_params(second)["s"] == ["120"]
    assert query_params(second)["query"] == ["bike"]
    assert query_params(third)["s"] == ["240"]
    assert "#" not in third


def test_single_page_site_has_no_url_pagination():
    adapter = create_scraper("facebook_marketplace")
    assert adapter.config.pagination.strategy == "none"
    assert adapter.next_page_url("https://www.facebook.com/marketplace/toronto/search?query=bike", 2) is None


def test_facebook_postprocess_sets_listing_id():
    adapter = create_scraper("facebook_marketplace")
    listing = Listing(
        site="facebook_marketplace",
        title="Bike",
        url="https://www.facebook.com/marketplace/item/123456789/?ref=search",
    )
    processed = adapter.postprocess_listing(listing)
    assert processed is not None
    assert processed.listing_id == "123456789"


def test_ebay_postprocess_filters_placeholder_and_sets_id():
    adapter = create_scraper("ebay")
    placeholder = Listing(
        site="ebay", title="Shop on eBay", url="https://www.ebay.com/itm/123456789012"
    )
    assert adapter.postprocess_listing(placeholder) is None

    listing = Listing(
        site="ebay",
        title="Trek Bike",
        url="https://www.ebay.com/itm/trek-domane-sl5/234567890123",
    )
    processed = adapter.postprocess_listing(listing)
    assert processed is not None
    assert processed.listing_id == "234567890123"


def test_craigslist_postprocess_sets_listing_id():
    adapter = create_scraper("craigslist")
    for url in (
        "https://sfbay.craigslist.org/eby/bik/d/berkeley-bike/7712345681.html",
        "https://www.craigslist.org/view/d/berkeley-bike/7712345681",
    ):
        listing = Listing(site="craigslist", title="Bike", url=url)
        processed = adapter.postprocess_listing(listing)
        assert processed is not None
        assert processed.listing_id == "7712345681"


def test_session_state_paths_and_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    adapter = create_scraper("facebook")
    assert adapter.state_file_path() == Path("sessions/facebook_marketplace.json")
    assert adapter._session_state_path() is None

    overridden = create_scraper("facebook", session_dir=tmp_path)
    assert overridden.state_file_path() == tmp_path / "facebook_marketplace.json"
    assert overridden._session_state_path() is None

    fb_file = tmp_path / "facebook_marketplace.json"
    fb_file.write_text("{}", encoding="utf-8")
    assert overridden._session_state_path() == fb_file

    manifest_config = replace(
        load_builtin_config("facebook_marketplace"),
        session=replace(load_builtin_config("facebook_marketplace").session, requires_login=True),
    )
    manifest = create_scraper("facebook", config=manifest_config, session_dir=tmp_path / "missing")
    assert manifest._session_state_path() == tmp_path / "missing" / "facebook_marketplace.json"

    ebay = create_scraper("ebay", session_dir=tmp_path)
    assert ebay._session_state_path() is None
    ebay_file = tmp_path / "ebay.json"
    ebay_file.write_text("{}", encoding="utf-8")
    assert ebay._session_state_path() == ebay_file


def test_http_settings_override_config_defaults(tmp_path: Path):
    settings = HttpSettings(impersonate="safari", timeout_s=7.5, proxy="http://proxy:8080")
    adapter = create_scraper("ebay", http_settings=settings, session_dir=tmp_path)
    assert adapter.settings is settings
    assert adapter.config.http.impersonate == "firefox"
    assert adapter.state_file_path() == tmp_path / "ebay.json"


def test_human_delay_uses_configured_range():
    sleeps: list[float] = []
    config = replace(
        load_builtin_config("ebay"),
        throttle=ThrottleConfig(min_delay_s=0.5, max_delay_s=1.5, navigation_retries=0),
    )
    adapter = create_scraper(
        "ebay",
        config=config,
        sleeper=sleeps.append,
        rng=random.Random(7),
    )
    adapter._human_delay()
    assert len(sleeps) == 1
    assert 0.5 <= sleeps[0] <= 1.5

    zero_config = replace(
        config, throttle=ThrottleConfig(min_delay_s=0.0, max_delay_s=0.0, navigation_retries=0)
    )
    zero_adapter = create_scraper("ebay", config=zero_config, sleeper=sleeps.append)
    zero_adapter._human_delay()
    assert len(sleeps) == 1


def test_require_location_helper():
    adapter = create_scraper("facebook")
    assert adapter._require_location(" Toronto ", "hint") == "Toronto"
    with pytest.raises(ValidationError, match="requires --location"):
        adapter._require_location("  ", "hint")
