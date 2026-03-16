from __future__ import annotations

# pylint: disable=protected-access,too-few-public-methods,duplicate-code

import asyncio
import unittest

from bs4 import BeautifulSoup

from mangabot.config import MangaEntry
from mangabot.mangapill import Chapter, MangapillClient


class FakeHTMLResponse:
    def __init__(self, html: str, *, status_error: Exception | None = None) -> None:
        self._html = html
        self._status_error = status_error

    async def __aenter__(self) -> FakeHTMLResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self._status_error is not None:
            raise self._status_error

    async def text(self) -> str:
        return self._html


class FakeSession:
    def __init__(self, responses: list[FakeHTMLResponse]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def get(self, url: str) -> FakeHTMLResponse:
        self.calls.append(url)
        return self.responses.pop(0)


class MangapillClientParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = MangapillClient(session=None)  # type: ignore[arg-type]

    def test_fetch_feed_reads_title_cover_and_chapters(self) -> None:
        session = FakeSession(
            [
                FakeHTMLResponse(
                    """
                    <html>
                      <head><meta property="og:image" content="/cover.webp" /></head>
                      <body>
                        <h1>One Piece</h1>
                        <section id="chapters">
                          <div data-filter-list>
                            <a href="/chapters/2-11176000/one-piece-chapter-1176" title="Chapter 1176">Read</a>
                          </div>
                        </section>
                      </body>
                    </html>
                    """
                )
            ]
        )
        client = MangapillClient(session=session)  # type: ignore[arg-type]
        entry = MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [])

        feed = asyncio.run(client.fetch_feed(entry))

        self.assertEqual(feed.manga_title, "One Piece")
        self.assertEqual(feed.cover_image_url, "https://mangapill.com/cover.webp")
        self.assertEqual(feed.chapters[0].title, "Chapter 1176")

    def test_fetch_feed_requires_chapters(self) -> None:
        session = FakeSession([FakeHTMLResponse("<html><body><h1>One Piece</h1></body></html>")])
        client = MangapillClient(session=session)  # type: ignore[arg-type]
        entry = MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [])

        with self.assertRaisesRegex(ValueError, "No chapter links found"):
            asyncio.run(client.fetch_feed(entry))

    def test_fetch_chapter_image_url_reads_chapter_page(self) -> None:
        session = FakeSession(
            [
                FakeHTMLResponse(
                    """
                    <html>
                      <body>
                        <img class="js-page" data-src="/file/mangapill/panel-1.webp" />
                      </body>
                    </html>
                    """
                )
            ]
        )
        client = MangapillClient(session=session)  # type: ignore[arg-type]

        image_url = asyncio.run(
            client.fetch_chapter_image_url(
                Chapter("Chapter 1176", "https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176")
            )
        )

        self.assertEqual(image_url, "https://mangapill.com/file/mangapill/panel-1.webp")

    def test_extract_chapter_image_url_prefers_first_page_image(self) -> None:
        soup = BeautifulSoup(
            """
            <html>
              <body>
                <img class="js-page" data-src="/file/mangapill/panel-1.webp" />
                <img class="js-page" data-src="/file/mangapill/panel-2.webp" />
              </body>
            </html>
            """,
            "html.parser",
        )

        image_url = self.client._extract_chapter_image_url(
            soup,
            "https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
        )

        self.assertEqual(image_url, "https://mangapill.com/file/mangapill/panel-1.webp")

    def test_extract_chapter_image_url_falls_back_to_src(self) -> None:
        soup = BeautifulSoup(
            """
            <html>
              <body>
                <img class="js-page" src="https://cdn.example.com/panel-1.jpeg" />
              </body>
            </html>
            """,
            "html.parser",
        )

        image_url = self.client._extract_chapter_image_url(
            soup,
            "https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
        )

        self.assertEqual(image_url, "https://cdn.example.com/panel-1.jpeg")

    def test_extract_chapters_ignores_duplicates_and_non_chapter_links(self) -> None:
        soup = BeautifulSoup(
            """
            <section id="chapters">
              <div data-filter-list>
                <a href="/chapters/2-11176000/one-piece-chapter-1176" title="Chapter 1176">Read</a>
                <a href="/chapters/2-11176000/one-piece-chapter-1176">Duplicate</a>
                <a href="/manga/2/one-piece">Series</a>
              </div>
            </section>
            """,
            "html.parser",
        )

        chapters = self.client._extract_chapters(soup, "https://mangapill.com/manga/2/one-piece")

        self.assertEqual(
            chapters,
            [
                Chapter(
                    title="Chapter 1176",
                    url="https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
                )
            ],
        )

    def test_extract_manga_title_falls_back_to_short_name(self) -> None:
        soup = BeautifulSoup("<html><body></body></html>", "html.parser")
        entry = MangaEntry(
            short_name="one-piece",
            url="https://mangapill.com/manga/2/one-piece",
            forum_tag_ids=[],
        )

        title = self.client._extract_manga_title(soup, entry)

        self.assertEqual(title, "one-piece")

    def test_extract_manga_title_uses_title_tag(self) -> None:
        soup = BeautifulSoup("<html><title>One Piece | MangaPill</title></html>", "html.parser")
        entry = MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [])
        self.assertEqual(self.client._extract_manga_title(soup, entry), "One Piece")

    def test_extract_cover_image_url_falls_back_to_img_selectors(self) -> None:
        soup = BeautifulSoup(
            """
            <html>
              <body>
                <img class="rounded" src="/fallback-cover.png" />
              </body>
            </html>
            """,
            "html.parser",
        )
        self.assertEqual(
            self.client._extract_cover_image_url(soup, "https://mangapill.com/manga/2/one-piece"),
            "https://mangapill.com/fallback-cover.png",
        )
