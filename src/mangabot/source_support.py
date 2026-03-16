from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import aiohttp

from .feed import FeedClient
from .mangapill import MangapillClient
from .webtoons import WebtoonsClient

MANGAPILL_HOSTS = {"mangapill.com", "www.mangapill.com"}
WEBTOONS_HOSTS = {"webtoons.com", "www.webtoons.com", "m.webtoons.com"}


def build_feed_client(session: aiohttp.ClientSession, url: str) -> FeedClient:
    parsed = urlparse(url)
    host = parsed.netloc.casefold()
    if host in MANGAPILL_HOSTS:
        return MangapillClient(session)
    if host in WEBTOONS_HOSTS:
        return WebtoonsClient(session)
    raise ValueError(f"Unsupported manga source host: {parsed.netloc or url}")


def validate_supported_manga_url(url: str, short_name: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"'{short_name}' URL must start with http:// or https://.")

    host = parsed.netloc.casefold()
    if host in MANGAPILL_HOSTS:
        if "/manga/" not in parsed.path:
            raise ValueError(f"'{short_name}' Mangapill URL must contain /manga/.")
        return

    if host in WEBTOONS_HOSTS:
        query = parse_qs(parsed.query)
        if not parsed.path.rstrip("/").endswith("/list"):
            raise ValueError(f"'{short_name}' WEBTOON URL must point to a series list page.")
        if not query.get("title_no"):
            raise ValueError(f"'{short_name}' WEBTOON URL must include title_no.")
        return

    raise ValueError(
        f"'{short_name}' URL must point to mangapill.com or webtoons.com."
    )
