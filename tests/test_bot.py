from __future__ import annotations

# pylint: disable=protected-access

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call

from mangabot.bot import MangaBot
from mangabot.config import MangaEntry
from mangabot.mangapill import Chapter


class MangaBotImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_chapter_image_url_uses_cache(self) -> None:
        bot = object.__new__(MangaBot)
        client = SimpleNamespace(fetch_chapter_image_url=AsyncMock(return_value="https://cdn.example.com/panel.webp"))
        chapter = Chapter(
            title="Chapter 1176",
            url="https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
        )
        cache: dict[str, str | None] = {}

        first_image = await MangaBot._fetch_chapter_image_url(bot, client, chapter, cache)
        second_image = await MangaBot._fetch_chapter_image_url(bot, client, chapter, cache)

        self.assertEqual(first_image, "https://cdn.example.com/panel.webp")
        self.assertEqual(second_image, "https://cdn.example.com/panel.webp")
        client.fetch_chapter_image_url.assert_awaited_once_with(chapter)
        self.assertEqual(cache[chapter.url], "https://cdn.example.com/panel.webp")

    async def test_build_post_image_file_prefers_chapter_image(self) -> None:
        bot = object.__new__(MangaBot)
        bot._build_image_file = AsyncMock(return_value="chapter-file")  # type: ignore[attr-defined]
        chapter = Chapter(
            title="Chapter 1176",
            url="https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
        )
        manga = MangaEntry(
            short_name="one-piece",
            url="https://mangapill.com/manga/2/one-piece",
            forum_tag_ids=[],
        )

        image_file = await MangaBot._build_post_image_file(
            bot,
            "https://cdn.example.com/panel.webp",
            chapter=chapter,
            cover_image_url="https://cdn.example.com/cover.webp",
            manga=manga,
        )

        self.assertEqual(image_file, "chapter-file")
        bot._build_image_file.assert_awaited_once_with(  # type: ignore[attr-defined]
            "https://cdn.example.com/panel.webp",
            referer_url=chapter.url,
        )

    async def test_build_post_image_file_falls_back_to_cover(self) -> None:
        bot = object.__new__(MangaBot)
        bot._build_image_file = AsyncMock(side_effect=[None, "cover-file"])  # type: ignore[attr-defined]
        chapter = Chapter(
            title="Chapter 1176",
            url="https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
        )
        manga = MangaEntry(
            short_name="one-piece",
            url="https://mangapill.com/manga/2/one-piece",
            forum_tag_ids=[],
        )

        image_file = await MangaBot._build_post_image_file(
            bot,
            "https://cdn.example.com/panel.webp",
            chapter=chapter,
            cover_image_url="https://cdn.example.com/cover.webp",
            manga=manga,
        )

        self.assertEqual(image_file, "cover-file")
        self.assertEqual(
            bot._build_image_file.await_args_list,  # type: ignore[attr-defined]
            [
                call("https://cdn.example.com/panel.webp", referer_url=chapter.url),
                call("https://cdn.example.com/cover.webp", referer_url=manga.url),
            ],
        )

    async def test_build_post_image_file_returns_none_without_images(self) -> None:
        bot = object.__new__(MangaBot)
        bot._build_image_file = AsyncMock(return_value=None)  # type: ignore[attr-defined]
        chapter = Chapter(title="Test chapter", url="https://mangapill.com/chapters/test")
        manga = MangaEntry(short_name="test", url="https://mangapill.com/manga/test", forum_tag_ids=[])

        image_file = await MangaBot._build_post_image_file(
            bot,
            None,
            chapter=chapter,
            cover_image_url=None,
            manga=manga,
        )

        self.assertIsNone(image_file)
        bot._build_image_file.assert_not_awaited()  # type: ignore[attr-defined]
