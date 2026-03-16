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
