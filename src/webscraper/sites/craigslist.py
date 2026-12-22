"""Craigslist adapter."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import quote_plus

from ..base import BaseScraper
from ..exceptions import ValidationError
from ..normalize import region_slug

_REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class CraigslistScraper(BaseScraper):
    site_name = "craigslist"
    display_name = "Craigslist"
    aliases = ("cl",)
    url_id_patterns = (
        r"/view/d/(?:[^/]+/)?([A-Za-z0-9]+)",
        r"/(\d+)\.html",
    )

    def build_search_url(self, query: str, location: Optional[str] = None) -> str:
        if not query or not query.strip():
            raise ValidationError("--query is required when --url is not provided.")
        cleaned_location = self._require_location(
            location, "Craigslist region subdomain, e.g. toronto, sfbay, newyork"
        )
        region = region_slug(cleaned_location)
        if not _REGION_RE.fullmatch(region):
            raise ValidationError(
                f"Invalid Craigslist region {location!r}. Use the subdomain only, "
                "for example toronto, sfbay or newyork."
            )
        template = self.config.search_url_template
        if not template:
            raise ValidationError(
                "Craigslist config is missing search_url_template; pass --url instead."
            )
        return template.format(region=region, query=quote_plus(query.strip()))
