from __future__ import annotations

# pylint: disable=duplicate-code

import re
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup

from .feed import Chapter, MangaFeed

if TYPE_CHECKING:
    from .config import MangaEntry


class WebtoonsClient:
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
            raise ValueError(f"No episode links found for {entry.short_name} ({entry.url}).")

        return MangaFeed(manga_title=manga_title, cover_image_url=cover_image_url, chapters=chapters)

    async def fetch_chapter_image_url(self, chapter: Chapter) -> str | None:
        async with self._session.get(chapter.url) as response:
            response.raise_for_status()
            html = await response.text()

        soup = BeautifulSoup(html, "html.parser")
        return self._extract_chapter_image_url(soup, chapter.url)

    def _extract_manga_title(self, soup: BeautifulSoup, entry: MangaEntry) -> str:
        for selector, attribute in (
            ('meta[property="og:title"]', "content"),
            ('meta[name="twitter:title"]', "content"),
            ("h1.subj", ""),
            ("h1", ""),
        ):
            element = soup.select_one(selector)
            if element is None:
                continue
            title = (
                str(element.get(attribute, "")).strip()
                if attribute
                else element.get_text(" ", strip=True)
            )
            cleaned_title = self._clean_title(title)
            if cleaned_title:
                return cleaned_title

        title_tag = soup.find("title")
        if title_tag is not None:
            cleaned_title = self._clean_title(title_tag.get_text(" ", strip=True))
            if cleaned_title:
                return cleaned_title

        return entry.short_name

    def _extract_cover_image_url(self, soup: BeautifulSoup, page_url: str) -> str | None:
        for selector, attribute in (
            ('meta[property="og:image"]', "content"),
            ('meta[name="twitter:image"]', "content"),
            ("img._thumbnail", "src"),
            ("img.poster", "src"),
            ("img", "src"),
        ):
            element = soup.select_one(selector)
            if element is None:
                continue
            raw_url = str(element.get(attribute, "")).strip()
            if not raw_url:
                continue
            return urljoin(page_url, raw_url)
        return None

    def _extract_chapters(self, soup: BeautifulSoup, page_url: str) -> list[Chapter]:
        seen_urls: set[str] = set()
        chapters: list[Chapter] = []

        for anchor in soup.select('a[href*="/viewer?"]'):
            href = str(anchor.get("href", "")).strip()
            if "title_no=" not in href:
                continue

            title = self._extract_episode_title(anchor)
            if not title:
                continue

            absolute_url = urljoin(page_url, href)
            normalized_url = absolute_url.rstrip("/")
            if normalized_url in seen_urls:
                continue

            seen_urls.add(normalized_url)
            chapters.append(Chapter(title=title, url=normalized_url))

        return chapters

    def _extract_episode_title(self, anchor: BeautifulSoup) -> str:
        for selector in (".subj", ".episode_cont .subj", ".info .subj", "span.subj"):
            element = anchor.select_one(selector)
            if element is None:
                continue
            text = element.get_text(" ", strip=True)
            if text:
                return self._normalize_whitespace(text)

        if anchor.get("title"):
            return self._normalize_whitespace(str(anchor.get("title")))

        full_text = self._normalize_whitespace(anchor.get_text(" ", strip=True))
        if not full_text:
            return ""
        if "date" in full_text.casefold() and "|" in full_text:
            full_text = full_text.split("|", 1)[0].strip()
        return full_text

    def _extract_chapter_image_url(self, soup: BeautifulSoup, page_url: str) -> str | None:
        for selector, attribute in (
            ("#_imageList img[data-url]", "data-url"),
            ("#_imageList img[data-src]", "data-src"),
            ("#_imageList img[src]", "src"),
            (".viewer_img img[data-url]", "data-url"),
            (".viewer_img img[data-src]", "data-src"),
            (".viewer_img img[src]", "src"),
        ):
            element = soup.select_one(selector)
            if element is None:
                continue
            raw_url = str(element.get(attribute, "")).strip()
            if not raw_url or raw_url.startswith("data:"):
                continue
            return urljoin(page_url, raw_url)
        return None

    def _clean_title(self, raw_title: str) -> str:
        title = self._normalize_whitespace(raw_title)
        title = re.sub(r"\s*\|\s*WEBTOON.*$", "", title, flags=re.IGNORECASE)
        return title.strip()

    def _normalize_whitespace(self, value: str) -> str:
        return " ".join(value.split())
