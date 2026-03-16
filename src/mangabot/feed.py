from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .config import MangaEntry


@dataclass(frozen=True, slots=True)
class Chapter:
    title: str
    url: str


@dataclass(frozen=True, slots=True)
class MangaFeed:
    manga_title: str
    cover_image_url: str | None
    chapters: list[Chapter]


class FeedClient(Protocol):
    async def fetch_feed(self, entry: MangaEntry) -> MangaFeed:
        """Fetch series metadata and the visible chapter list."""

    async def fetch_chapter_image_url(self, chapter: Chapter) -> str | None:
        """Fetch the first presentable image URL for a chapter page."""
