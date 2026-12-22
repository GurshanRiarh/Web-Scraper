"""eBay adapter."""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote_plus

from ..base import BaseScraper
from ..exceptions import ValidationError
from ..models import Listing


class EbayScraper(BaseScraper):
    site_name = "ebay"
    display_name = "eBay"
    aliases = ("e_bay",)
    url_id_patterns = (r"/itm/(?:[^/?#]+/)?(\d+)",)

    def build_search_url(self, query: str, location: Optional[str] = None) -> str:
        if not query or not query.strip():
            raise ValidationError("--query is required when --url is not provided.")
        template = self.config.search_url_template
        if not template:
            raise ValidationError("eBay config is missing search_url_template; pass --url instead.")
        url = template.format(
            query=quote_plus(query.strip()),
            per_page=self.config.per_page or 60,
        )
        if location and location.strip():
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}_stpos={quote_plus(location.strip())}"
        return url

    def postprocess_listing(self, listing: Listing) -> Optional[Listing]:
        listing = super().postprocess_listing(listing)
        if listing is None:
            return None
        if listing.title.strip().lower() == "shop on ebay":
            return None
        return listing
