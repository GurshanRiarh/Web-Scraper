"""Facebook Marketplace adapter."""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote_plus

from ..base import BaseScraper
from ..exceptions import ValidationError
from ..normalize import region_slug


class FacebookMarketplaceScraper(BaseScraper):
    site_name = "facebook_marketplace"
    display_name = "Facebook Marketplace"
    aliases = ("facebook", "fb", "fb_marketplace", "marketplace")
    url_id_patterns = (r"/marketplace/item/(\d+)",)

    def build_search_url(self, query: str, location: Optional[str] = None) -> str:
        if not query or not query.strip():
            raise ValidationError("--query is required when --url is not provided.")
        cleaned_location = self._require_location(
            location, "Marketplace location slug, e.g. toronto or nyc"
        )
        region = region_slug(cleaned_location)
        if not region:
            raise ValidationError(
                f"Could not derive a Marketplace region slug from location {location!r}. "
                "Use a simple city slug such as toronto or nyc."
            )
        template = self.config.search_url_template
        if not template:
            raise ValidationError(
                "Facebook Marketplace config is missing search_url_template; pass --url instead."
            )
        return template.format(region=region, query=quote_plus(query.strip()))
