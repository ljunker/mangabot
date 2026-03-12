from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup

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


class MangapillClient:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def fetch_feed(self, entry: MangaEntry) -> MangaFeed:
        async with self._session.get(entry.url) as response:
            response.raise_for_status()
            html = await response.text()

        soup = BeautifulSoup(html, "html.parser")
        manga_title = self._extract_manga_title(soup, entry)
        cover_image_url = self._extract_cover_image_url(soup, entry.url)
        chapters = self._extract_chapters(soup, entry.url)
        if not chapters:
            raise ValueError(f"No chapter links found for {entry.short_name} ({entry.url}).")

        return MangaFeed(manga_title=manga_title, cover_image_url=cover_image_url, chapters=chapters)

    async def fetch_chapter_image_url(self, chapter: Chapter) -> str | None:
        async with self._session.get(chapter.url) as response:
            response.raise_for_status()
            html = await response.text()

        soup = BeautifulSoup(html, "html.parser")
        return self._extract_chapter_image_url(soup, chapter.url)

    def _extract_manga_title(self, soup: BeautifulSoup, entry: MangaEntry) -> str:
        header = soup.find("h1")
        if header:
            title = header.get_text(" ", strip=True)
            if title:
                return title

        title_tag = soup.find("title")
        if title_tag:
            title = title_tag.get_text(" ", strip=True)
            if title:
                return title.replace("| MangaPill", "").strip()

        return entry.short_name

    def _extract_chapters(self, soup: BeautifulSoup, page_url: str) -> list[Chapter]:
        seen_urls: set[str] = set()
        chapters: list[Chapter] = []

        for anchor in soup.select("#chapters [data-filter-list] a[href]"):
            href = anchor.get("href", "").strip()
            if "/chapters/" not in href:
                continue

            title = (anchor.get("title") or anchor.get_text(" ", strip=True)).strip()
            if not title:
                continue

            absolute_url = urljoin(page_url, href)
            normalized_url = absolute_url.rstrip("/")
            if normalized_url in seen_urls:
                continue

            seen_urls.add(normalized_url)
            chapters.append(Chapter(title=title, url=normalized_url))

        return chapters

    def _extract_cover_image_url(self, soup: BeautifulSoup, page_url: str) -> str | None:
        for selector, attribute in (
            ('meta[property="og:image"]', "content"),
            ('meta[name="twitter:image"]', "content"),
            (".container img.img-fluid", "src"),
            ("img.object-cover", "src"),
            ("img.rounded", "src"),
        ):
            element = soup.select_one(selector)
            if element is None:
                continue
            raw_url = str(element.get(attribute, "")).strip()
            if not raw_url:
                continue
            return urljoin(page_url, raw_url)
        return None

    def _extract_chapter_image_url(self, soup: BeautifulSoup, page_url: str) -> str | None:
        for selector, attribute in (
            ("img.js-page", "data-src"),
            ("img.js-page", "src"),
            ("chapter-page img[data-src]", "data-src"),
            ("chapter-page img[src]", "src"),
        ):
            element = soup.select_one(selector)
            if element is None:
                continue
            raw_url = str(element.get(attribute, "")).strip()
            if not raw_url:
                continue
            return urljoin(page_url, raw_url)
        return None
