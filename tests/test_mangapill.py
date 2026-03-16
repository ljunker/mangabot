from __future__ import annotations

# pylint: disable=protected-access

import unittest

from bs4 import BeautifulSoup

from mangabot.config import MangaEntry
from mangabot.mangapill import Chapter, MangapillClient


class MangapillClientParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = MangapillClient(session=None)  # type: ignore[arg-type]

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
