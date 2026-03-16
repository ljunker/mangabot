from __future__ import annotations

# pylint: disable=protected-access,too-few-public-methods,duplicate-code

import asyncio
import unittest

from bs4 import BeautifulSoup

from mangabot.config import MangaEntry
from mangabot.feed import Chapter
from mangabot.webtoons import WebtoonsClient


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


class WebtoonsClientParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = WebtoonsClient(session=None)  # type: ignore[arg-type]

    def test_fetch_feed_reads_title_cover_and_episodes(self) -> None:
        session = FakeSession(
            [
                FakeHTMLResponse(
                    """
                    <html>
                      <head>
                        <meta property="og:title" content="Dungeon Crawler Carl | WEBTOON" />
                        <meta property="og:image" content="https://webtoons-static.example.com/cover.jpg" />
                      </head>
                      <body>
                        <ul id="_listUl">
                          <li>
                            <a href="/en/fantasy/dungeon-crawler-carl/episode-30/viewer?title_no=8177&episode_no=30">
                              <span class="subj">Episode 30</span>
                            </a>
                          </li>
                        </ul>
                      </body>
                    </html>
                    """
                )
            ]
        )
        client = WebtoonsClient(session=session)  # type: ignore[arg-type]
        entry = MangaEntry(
            "dungeon-crawler-carl",
            "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177",
            [],
        )

        feed = asyncio.run(client.fetch_feed(entry))

        self.assertEqual(feed.manga_title, "Dungeon Crawler Carl")
        self.assertEqual(feed.cover_image_url, "https://webtoons-static.example.com/cover.jpg")
        self.assertEqual(feed.chapters[0].title, "Episode 30")
        self.assertEqual(
            feed.chapters[0].url,
            "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/episode-30/viewer?title_no=8177&episode_no=30",
        )

    def test_fetch_feed_requires_episodes(self) -> None:
        session = FakeSession([FakeHTMLResponse("<html><body><h1>No Episodes</h1></body></html>")])
        client = WebtoonsClient(session=session)  # type: ignore[arg-type]
        entry = MangaEntry(
            "dungeon-crawler-carl",
            "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177",
            [],
        )

        with self.assertRaisesRegex(ValueError, "No episode links found"):
            asyncio.run(client.fetch_feed(entry))

    def test_fetch_chapter_image_url_reads_viewer_page(self) -> None:
        session = FakeSession(
            [
                FakeHTMLResponse(
                    """
                    <html>
                      <body>
                        <div id="_imageList">
                          <img data-url="https://webtoons-static.example.com/episode-30-panel-1.jpg" />
                        </div>
                      </body>
                    </html>
                    """
                )
            ]
        )
        client = WebtoonsClient(session=session)  # type: ignore[arg-type]

        image_url = asyncio.run(
            client.fetch_chapter_image_url(
                Chapter(
                    "Episode 30",
                    "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/episode-30/viewer?title_no=8177&episode_no=30",
                )
            )
        )

        self.assertEqual(image_url, "https://webtoons-static.example.com/episode-30-panel-1.jpg")

    def test_extract_chapters_ignores_duplicates(self) -> None:
        soup = BeautifulSoup(
            """
            <ul id="_listUl">
              <li>
                <a href="/en/fantasy/dungeon-crawler-carl/episode-30/viewer?title_no=8177&episode_no=30">
                  <span class="subj">Episode 30</span>
                </a>
              </li>
              <li>
                <a href="/en/fantasy/dungeon-crawler-carl/episode-30/viewer?title_no=8177&episode_no=30">
                  <span class="subj">Episode 30 duplicate</span>
                </a>
              </li>
            </ul>
            """,
            "html.parser",
        )

        chapters = self.client._extract_chapters(
            soup,
            "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177",
        )

        self.assertEqual(
            chapters,
            [
                Chapter(
                    title="Episode 30",
                    url="https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/episode-30/viewer?title_no=8177&episode_no=30",
                )
            ],
        )

    def test_extract_chapter_image_url_prefers_first_image(self) -> None:
        soup = BeautifulSoup(
            """
            <div id="_imageList">
              <img data-url="https://webtoons-static.example.com/panel-1.jpg" />
              <img data-url="https://webtoons-static.example.com/panel-2.jpg" />
            </div>
            """,
            "html.parser",
        )

        image_url = self.client._extract_chapter_image_url(
            soup,
            "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/episode-30/viewer?title_no=8177&episode_no=30",
        )

        self.assertEqual(image_url, "https://webtoons-static.example.com/panel-1.jpg")

    def test_extract_manga_title_falls_back_to_title_tag_and_short_name(self) -> None:
        title_soup = BeautifulSoup("<html><title>Dungeon Crawler Carl | WEBTOON</title></html>", "html.parser")
        entry = MangaEntry(
            "dungeon-crawler-carl",
            "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177",
            [],
        )
        self.assertEqual(self.client._extract_manga_title(title_soup, entry), "Dungeon Crawler Carl")

        empty_soup = BeautifulSoup("<html><body></body></html>", "html.parser")
        self.assertEqual(self.client._extract_manga_title(empty_soup, entry), "dungeon-crawler-carl")

    def test_extract_cover_episode_title_and_image_fallbacks(self) -> None:
        cover_soup = BeautifulSoup(
            """
            <html>
              <body>
                <img class="_thumbnail" src="/fallback-cover.jpg" />
              </body>
            </html>
            """,
            "html.parser",
        )
        self.assertEqual(
            self.client._extract_cover_image_url(
                cover_soup,
                "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177",
            ),
            "https://www.webtoons.com/fallback-cover.jpg",
        )

        title_anchor = BeautifulSoup(
            '<a href="/viewer?title_no=8177&episode_no=31" title="Episode 31"></a>',
            "html.parser",
        ).select_one("a")
        assert title_anchor is not None
        self.assertEqual(self.client._extract_episode_title(title_anchor), "Episode 31")

        text_anchor = BeautifulSoup(
            '<a href="/viewer?title_no=8177&episode_no=32">Episode 32 | date 2026-03-16</a>',
            "html.parser",
        ).select_one("a")
        assert text_anchor is not None
        self.assertEqual(self.client._extract_episode_title(text_anchor), "Episode 32")

        image_soup = BeautifulSoup(
            """
            <div class="viewer_img">
              <img data-url="data:image/gif;base64,AAAA" />
              <img data-src="/episode-32-panel-1.jpg" />
            </div>
            """,
            "html.parser",
        )
        self.assertEqual(
            self.client._extract_chapter_image_url(
                image_soup,
                "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/episode-32/viewer?title_no=8177&episode_no=32",
            ),
            "https://www.webtoons.com/episode-32-panel-1.jpg",
        )
