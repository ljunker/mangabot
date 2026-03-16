from __future__ import annotations

import unittest

from mangabot.source_support import build_feed_client, validate_supported_manga_url


class SourceSupportTests(unittest.TestCase):
    def test_build_feed_client_selects_supported_sources(self) -> None:
        self.assertEqual(
            type(build_feed_client(object(), "https://mangapill.com/manga/2/one-piece")).__name__,
            "MangapillClient",
        )
        self.assertEqual(
            type(build_feed_client(object(), "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177")).__name__,
            "WebtoonsClient",
        )

    def test_build_feed_client_rejects_unknown_host(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported manga source host"):
            build_feed_client(object(), "https://example.com/series/1")

    def test_validate_supported_manga_url_rejects_invalid_source_shapes(self) -> None:
        with self.assertRaisesRegex(ValueError, "Mangapill URL must contain /manga/"):
            validate_supported_manga_url("https://mangapill.com/chapters/2-1/one-piece-chapter-1", "one-piece")

        with self.assertRaisesRegex(ValueError, "WEBTOON URL must point to a series list page"):
            validate_supported_manga_url(
                "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/episode-1/viewer?title_no=8177&episode_no=1",
                "dungeon-crawler-carl",
            )
