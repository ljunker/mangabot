from __future__ import annotations

# pylint: disable=protected-access,too-few-public-methods,duplicate-code,consider-using-with

import asyncio
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import aiohttp
from discord import app_commands
from PIL import Image

from mangabot.bot import MangaBot
from mangabot.config import GuildConfig, MangaEntry
from mangabot.database import ConfigStore
from mangabot.mangapill import Chapter, MangaFeed
from mangabot.models import BotRuntimeStatus
from mangabot.state import StateStore
from mangabot.webtoons import WebtoonsClient


class FakeDownloadResponse:
    def __init__(self, *, body: bytes = b"", headers: dict[str, str] | None = None, error: Exception | None = None):
        self._body = body
        self.headers = headers or {}
        self._error = error

    async def __aenter__(self) -> FakeDownloadResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

    async def read(self) -> bytes:
        return self._body


class FakeHTTPSession:
    def __init__(self, responses: list[FakeDownloadResponse]):
        self.responses = responses
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers: dict[str, str]) -> FakeDownloadResponse:
        self.calls.append((url, headers))
        return self.responses.pop(0)


class FakeForumTag:
    def __init__(self, tag_id: int, name: str):
        self.id = tag_id
        self.name = name
        self.moderated = False


class BotBehaviourTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = ConfigStore(Path(self.temp_dir.name) / "bot.db")
        self.addCleanup(self.store.close)
        self.state_store = StateStore(Path(self.temp_dir.name) / "state.json")

    def _build_bot(self) -> MangaBot:
        bot = object.__new__(MangaBot)
        bot._config_store = self.store
        bot._state_store = self.state_store
        bot._started_at = "2026-03-16T10:00:00+00:00"
        bot._poll_in_progress = False
        bot._last_poll_started_at = None
        bot._last_poll_finished_at = None
        bot._last_successful_poll_at = None
        bot._last_poll_error = None
        bot._last_announcement_at = None
        bot._http_session = None
        bot._commands_synced = False
        bot._settings = SimpleNamespace(poll_interval_seconds=300, request_timeout_seconds=20, web=None)
        bot.is_ready = Mock(return_value=True)
        return bot

    async def test_process_feed_primes_state_then_announces_unseen_chapters(self) -> None:
        bot = self._build_bot()
        bot._announce_chapter = AsyncMock()
        bot._fetch_chapter_image_url = AsyncMock(side_effect=["image-2", "image-3"])
        forum_channel = SimpleNamespace(guild=SimpleNamespace(id=7))
        manga = MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [])
        chapters = [
            Chapter("Chapter 3", "chapter-3"),
            Chapter("Chapter 2", "chapter-2"),
            Chapter("Chapter 1", "chapter-1"),
        ]

        await bot._process_feed(AsyncMock(), "guild:7", forum_channel, manga, chapters, "One Piece", "cover", {})
        self.assertEqual(self.state_store.get_last_seen("guild:7", "one-piece"), "chapter-3")
        bot._announce_chapter.assert_not_awaited()

        await bot._process_feed(AsyncMock(), "guild:7", forum_channel, manga, chapters, "One Piece", "cover", {})
        self.assertEqual(self.state_store.get_last_seen("guild:7", "one-piece"), "chapter-3")
        bot._announce_chapter.assert_not_awaited()

        self.state_store.set_last_seen("guild:7", "one-piece", "chapter-1")
        await bot._process_feed(AsyncMock(), "guild:7", forum_channel, manga, chapters, "One Piece", "cover", {})

        self.assertEqual(bot._announce_chapter.await_count, 2)
        first_call = bot._announce_chapter.await_args_list[0].args
        second_call = bot._announce_chapter.await_args_list[1].args
        self.assertEqual(first_call[6], "cover")
        self.assertEqual(first_call[7].title, "Chapter 2")
        self.assertEqual(second_call[7].title, "Chapter 3")

    async def test_setup_ready_close_and_guild_join_lifecycle(self) -> None:
        bot = self._build_bot()
        bot._settings = SimpleNamespace(
            poll_interval_seconds=300,
            request_timeout_seconds=20,
            web=SimpleNamespace(host="127.0.0.1", port=8080),
        )
        fake_http_session = SimpleNamespace(close=AsyncMock())
        fake_web_interface = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
        poll_task = asyncio.get_running_loop().create_future()
        poll_task.set_result(None)

        def fake_create_task(coro, name=None):  # pylint: disable=unused-argument
            coro.close()
            return poll_task

        with patch("mangabot.bot.aiohttp.ClientSession", return_value=fake_http_session), patch(
            "mangabot.bot.WebInterface", return_value=fake_web_interface
        ), patch("mangabot.bot.asyncio.create_task", side_effect=fake_create_task) as create_task:
            await bot.setup_hook()

        create_task.assert_called_once()
        fake_web_interface.start.assert_awaited_once()
        self.assertIs(bot._http_session, fake_http_session)
        self.assertIs(bot._web_interface, fake_web_interface)

        with patch.object(MangaBot, "user", new_callable=PropertyMock, return_value=SimpleNamespace(id=1, __str__=lambda self: "bot-user")), patch(
            "mangabot.bot.LOGGER.info"
        ) as logger_info:
            bot._sync_app_commands = AsyncMock()
            await bot.on_ready()
            bot._sync_app_commands.assert_awaited_once()
            logger_info.assert_called()

        bot._sync_guild_app_commands = AsyncMock()
        await bot.on_guild_join(SimpleNamespace(id=7))
        bot._sync_guild_app_commands.assert_awaited_once()

        bot._poll_task = poll_task
        with patch("discord.Client.close", new=AsyncMock()) as super_close:
            await bot.close()
        fake_web_interface.close.assert_awaited_once()
        fake_http_session.close.assert_awaited_once()
        super_close.assert_awaited_once()

    async def test_poll_forever_handles_success_and_failure(self) -> None:
        bot = self._build_bot()
        bot.wait_until_ready = AsyncMock()
        bot._check_once = AsyncMock()
        bot._notify_global_error = AsyncMock()

        state = iter([False, True])
        bot.is_closed = Mock(side_effect=lambda: next(state))
        with patch("mangabot.bot.asyncio.sleep", new=AsyncMock()) as sleep:
            await bot._poll_forever()
        bot._check_once.assert_awaited_once()
        sleep.assert_awaited_once()

        bot = self._build_bot()
        bot.wait_until_ready = AsyncMock()
        bot._check_once = AsyncMock(side_effect=RuntimeError("boom"))
        bot._notify_global_error = AsyncMock()
        state = iter([False, True])
        bot.is_closed = Mock(side_effect=lambda: next(state))
        with patch("mangabot.bot.asyncio.sleep", new=AsyncMock()):
            await bot._poll_forever()
        self.assertEqual(bot._last_poll_error, "Polling cycle failed: boom")
        bot._notify_global_error.assert_awaited_once()

    async def test_check_once_reports_channel_polling_and_posting_failures(self) -> None:
        bot = self._build_bot()
        config_a = GuildConfig("guild:7", 7, 100, 200, [MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [])])
        config_b = GuildConfig(
            "guild:8",
            8,
            101,
            201,
            [MangaEntry("dungeon-crawler-carl", "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177", [])],
        )
        config_c = GuildConfig("guild:9", 9, 102, 202, [MangaEntry("sakamoto-days", "https://mangapill.com/manga/1/sakamoto-days", [])])
        bot._config_store = SimpleNamespace(list_guild_configs=lambda: [config_a, config_b, config_c])
        bot._require_http_session = Mock(return_value=object())
        forum_channel = SimpleNamespace(guild=SimpleNamespace(id=8))
        bot._get_forum_channel = AsyncMock(side_effect=[RuntimeError("no forum"), forum_channel, forum_channel])
        bot._notify_guild_error = AsyncMock()
        bot._fetch_feed = AsyncMock(
            side_effect=[
                MangaFeed("Kagurabachi", "cover", [Chapter("Chapter 1", "chapter-1")]),
                RuntimeError("poll failed"),
            ]
        )
        bot._process_feed = AsyncMock(side_effect=RuntimeError("post failed"))

        await bot._check_once()

        self.assertEqual(bot._notify_guild_error.await_count, 3)
        calls = bot._notify_guild_error.await_args_list
        self.assertEqual(calls[0].args[1], "Forum channel error")
        self.assertEqual(calls[1].args[1], "Manga posting error: dungeon-crawler-carl")
        self.assertEqual(calls[1].args[2], "Posting failed for manga `dungeon-crawler-carl`: post failed")
        self.assertEqual(calls[2].args[1], "Manga polling error: sakamoto-days")
        self.assertEqual(calls[2].args[2], "Polling failed for manga `sakamoto-days`: poll failed")

    async def test_get_feed_client_selects_source_from_url(self) -> None:
        bot = self._build_bot()
        bot._http_session = object()

        mangapill_client = bot._get_feed_client(
            MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [])
        )
        webtoons_client = bot._get_feed_client(
            MangaEntry(
                "dungeon-crawler-carl",
                "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177",
                [],
            )
        )

        self.assertEqual(type(mangapill_client).__name__, "MangapillClient")
        self.assertIsInstance(webtoons_client, WebtoonsClient)

    async def test_admin_channel_validation_and_http_session_requirement(self) -> None:
        bot = self._build_bot()
        with self.assertRaisesRegex(RuntimeError, "HTTP session was not initialized"):
            bot._require_http_session()

        class FakeTextChannel:
            def __init__(self, channel_id: int, guild_id: int, *, can_send: bool = True):
                self.id = channel_id
                self.guild = SimpleNamespace(id=guild_id, me=object())
                self._can_send = can_send

            def permissions_for(self, _member):
                return SimpleNamespace(send_messages=self._can_send)

        with patch("mangabot.bot.discord.TextChannel", FakeTextChannel):
            bot.get_channel = Mock(return_value=FakeTextChannel(200, 8, can_send=False))
            with self.assertRaisesRegex(PermissionError, "cannot send messages"):
                await bot.validate_admin_channel_assignment(8, 200)

    async def test_send_test_announcement_uses_live_feed_and_fallback(self) -> None:
        bot = self._build_bot()
        self.store.upsert_guild_config(7, 100)
        self.store.add_manga(7, "one-piece", "https://mangapill.com/manga/2/one-piece")
        guild_config = self.store.get_guild_config(7)
        assert guild_config is not None

        forum_channel = SimpleNamespace(guild=SimpleNamespace(id=7))
        bot._get_forum_channel = AsyncMock(return_value=forum_channel)
        bot._require_http_session = Mock(return_value=object())
        bot._fetch_feed = AsyncMock(
            return_value=MangaFeed(
                manga_title="One Piece",
                cover_image_url="cover",
                chapters=[Chapter("Chapter 1176", "chapter-1176")],
            )
        )
        bot._fetch_chapter_image_url = AsyncMock(return_value="panel")
        bot._announce_chapter = AsyncMock()

        await bot.send_test_announcement(7)
        call = bot._announce_chapter.await_args
        self.assertEqual(call.args[0], guild_config.scope_key)
        self.assertEqual(call.kwargs["manga_title"], "One Piece")
        self.assertEqual(call.kwargs["chapter_image_url"], "panel")
        self.assertTrue(call.kwargs["is_test"])

        bot._announce_chapter.reset_mock()
        bot._fetch_feed.side_effect = RuntimeError("boom")
        await bot.send_test_announcement(7)
        fallback_call = bot._announce_chapter.await_args
        self.assertEqual(fallback_call.kwargs["manga_title"], "one-piece")
        self.assertEqual(fallback_call.kwargs["chapter"].title, "Test chapter")

    async def test_send_test_announcement_requires_saved_guild(self) -> None:
        bot = self._build_bot()
        with self.assertRaisesRegex(ValueError, "Save the guild settings first"):
            await bot.send_test_announcement(99)

    async def test_announce_chapter_creates_thread_and_records_history(self) -> None:
        bot = self._build_bot()
        bot._resolve_forum_tags = Mock(return_value=[SimpleNamespace(id=1)])
        bot._build_post_image_file = AsyncMock(return_value=SimpleNamespace(filename="cover.png"))
        bot._iso_utc_now = Mock(return_value="now")

        create_thread = AsyncMock(return_value=SimpleNamespace(thread=SimpleNamespace(id=808)))
        forum_channel = SimpleNamespace(create_thread=create_thread)
        manga = MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [1])
        chapter = Chapter("Chapter 1176", "https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176")

        await bot._announce_chapter(
            "guild:7",
            7,
            forum_channel,
            manga,
            "One Piece",
            "panel",
            "cover",
            chapter,
            is_test=True,
        )

        create_thread.assert_awaited_once()
        recorded = self.store.list_recent_announcements(limit=1)[0]
        self.assertEqual(recorded.thread_id, 808)
        self.assertTrue(recorded.is_test)
        self.assertEqual(recorded.chapter_title, "Chapter 1176")
        self.assertEqual(bot._last_announcement_at, "now")

    async def test_build_image_file_downloads_and_handles_errors(self) -> None:
        bot = self._build_bot()
        source_image = io.BytesIO()
        Image.new("RGB", (1200, 900), "red").save(source_image, format="PNG")
        bot._http_session = FakeHTTPSession(
            [
                FakeDownloadResponse(body=source_image.getvalue(), headers={"Content-Type": "image/png"}),
                FakeDownloadResponse(error=aiohttp.ClientError("boom")),
            ]
        )

        image_file = await bot._build_image_file("https://cdn.example.com/panel.webp", referer_url="https://mangapill.com")
        self.assertIsNotNone(image_file)
        assert image_file is not None
        self.assertEqual(image_file.filename, "cover.jpg")
        with Image.open(image_file.fp) as posted_image:
            self.assertEqual(posted_image.format, "JPEG")
            self.assertLessEqual(posted_image.width, 500)
            self.assertLessEqual(posted_image.height, 500)

        missing_file = await bot._build_image_file("https://cdn.example.com/panel.webp", referer_url="https://mangapill.com")
        self.assertIsNone(missing_file)

    async def test_channel_validation_and_tag_catalog(self) -> None:
        bot = self._build_bot()

        class FakeForumChannel:
            def __init__(self, channel_id: int, guild_id: int):
                self.id = channel_id
                self.guild = SimpleNamespace(id=guild_id)
                self.available_tags = [FakeForumTag(1, "New")]
                self.flags = SimpleNamespace(require_tag=True)

        with patch("mangabot.bot.discord.ForumChannel", FakeForumChannel):
            bot.get_channel = Mock(return_value=FakeForumChannel(100, 7))
            channel = await bot._get_forum_channel(GuildConfig("guild:7", 7, 100, None, []), {})
            self.assertEqual(channel.id, 100)

            await bot.validate_forum_channel_assignment(7, 100)
            catalog = await bot.list_forum_tags(7, 100)
            self.assertEqual(catalog.tags[0].name, "New")
            self.assertTrue(catalog.requires_tag)

    async def test_get_admin_channel_and_notifications(self) -> None:
        bot = self._build_bot()

        class FakeTextChannel:
            def __init__(self, channel_id: int, guild_id: int, *, can_send: bool = True):
                self.id = channel_id
                self.guild = SimpleNamespace(id=guild_id, me=object())
                self._can_send = can_send
                self.send = AsyncMock()

            def permissions_for(self, _member):
                return SimpleNamespace(send_messages=self._can_send)

        guild_config = GuildConfig("guild:7", 7, 100, 200, [])
        with patch("mangabot.bot.discord.TextChannel", FakeTextChannel):
            bot.get_channel = Mock(return_value=FakeTextChannel(200, 7))
            channel = await bot._get_admin_channel(guild_config, {})
            self.assertEqual(channel.id, 200)

            await bot._notify_guild_error(guild_config, "Forum channel error", "detail")
            channel.send.assert_awaited_once()

            bot._notify_guild_error = AsyncMock()
            self.store.upsert_guild_config(7, 100)
            self.store.set_admin_channel_id(7, 200)
            self.store.upsert_guild_config(8, 101)
            self.store.set_admin_channel_id(8, 200)
            await bot._notify_global_error("broken")
            bot._notify_guild_error.assert_awaited_once()

    async def test_manage_guild_messages_and_autocomplete_helpers(self) -> None:
        bot = self._build_bot()
        self.store.upsert_guild_config(7, 100)
        self.store.add_manga(7, "one-piece", "https://mangapill.com/manga/2/one-piece")
        self.store.add_command_role_id(7, "add-manga", 555)

        class FakeMember:
            def __init__(self, *, administrator: bool, manage_guild: bool, role_ids: list[int] | None = None):
                self.guild_permissions = SimpleNamespace(
                    administrator=administrator,
                    manage_guild=manage_guild,
                )
                self.roles = [SimpleNamespace(id=role_id) for role_id in (role_ids or [])]

        class FakeForumChannel:
            def __init__(self):
                self.available_tags = [FakeForumTag(1, "News"), FakeForumTag(2, "Spoilers")]
                self.flags = SimpleNamespace(require_tag=True)

        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=7),
            user=FakeMember(administrator=False, manage_guild=True),
            response=SimpleNamespace(
                is_done=Mock(return_value=False),
                send_message=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        with patch("mangabot.bot.discord.Member", FakeMember):
            await bot._ensure_manage_guild(interaction)
            await bot._ensure_command_access(interaction, "add-manga")

            denied_interaction = SimpleNamespace(
                guild=SimpleNamespace(id=7),
                user=FakeMember(administrator=False, manage_guild=False, role_ids=[]),
            )
            with self.assertRaisesRegex(app_commands.CheckFailure, "configured command role"):
                await bot._ensure_command_access(denied_interaction, "add-manga")

            role_interaction = SimpleNamespace(
                guild=SimpleNamespace(id=7),
                user=FakeMember(administrator=False, manage_guild=False, role_ids=[555]),
            )
            await bot._ensure_command_access(role_interaction, "add")

        await bot._send_interaction_message(interaction, "ok")
        interaction.response.send_message.assert_awaited_once_with("ok", ephemeral=True)

        interaction.response.is_done.return_value = True
        await bot._send_interaction_message(interaction, "later")
        interaction.followup.send.assert_awaited_once_with("later", ephemeral=True)

        self.assertEqual(bot._match_forum_tags_by_name(FakeForumChannel(), ["news", "News"])[0].name, "News")
        with self.assertRaisesRegex(ValueError, "requires at least one configured tag"):
            bot._match_forum_tags_by_name(FakeForumChannel(), [""])

        with self.assertRaisesRegex(ValueError, "Unknown manga"):
            bot._get_manga_entry(GuildConfig("guild:7", 7, 100, None, []), "missing")

        bot._get_forum_channel = AsyncMock(return_value=FakeForumChannel())
        choices = await bot._autocomplete_forum_tags(SimpleNamespace(guild=SimpleNamespace(id=7)), "spo")
        self.assertEqual([choice.value for choice in choices], ["Spoilers"])

        with patch.object(MangaBot, "guilds", new_callable=PropertyMock, return_value=[SimpleNamespace(id=7)]):
            runtime = bot.get_runtime_status()
        self.assertIsInstance(runtime, BotRuntimeStatus)

    async def test_misc_helpers(self) -> None:
        bot = self._build_bot()
        with patch.object(MangaBot, "guilds", new_callable=PropertyMock, return_value=[SimpleNamespace(id=1), SimpleNamespace(id=2)]):
            self.assertEqual(bot.get_connected_guild_ids(), {1, 2})
        self.assertEqual(bot._build_thread_name("one-piece", "Chapter 1176", is_test=True), "TEST | one-piece - Chapter 1176")
        self.assertEqual(bot._collect_unseen_chapters([Chapter("A", "a"), Chapter("B", "b")], "missing")[0].url, "a")

        forum_channel = SimpleNamespace(
            available_tags=[FakeForumTag(1, "News"), FakeForumTag(2, "Spoilers")],
            flags=SimpleNamespace(require_tag=False),
        )
        self.assertEqual(bot._format_forum_tag_names(forum_channel, [1, 3]), "`News`, `missing:3`")
        self.assertEqual(bot._resolve_forum_tags(forum_channel, [2])[0].name, "Spoilers")
        with self.assertRaisesRegex(ValueError, "no longer exist"):
            bot._resolve_forum_tags(forum_channel, [9])

        self.assertEqual(bot._extract_thread_id(SimpleNamespace(thread=SimpleNamespace(id=9))), 9)
        self.assertIsNone(bot._extract_thread_id(object()))

    async def test_sync_helpers(self) -> None:
        bot = self._build_bot()
        bot.tree = SimpleNamespace(
            clear_commands=Mock(),
            copy_global_to=Mock(),
            sync=AsyncMock(),
        )

        await bot._sync_guild_app_commands(SimpleNamespace(id=1))
        bot.tree.sync.assert_awaited_once()

        bot._sync_guild_app_commands = AsyncMock()
        with patch.object(MangaBot, "guilds", new_callable=PropertyMock, return_value=[SimpleNamespace(id=1), SimpleNamespace(id=2)]):
            await bot._sync_app_commands()
        self.assertEqual(bot._sync_guild_app_commands.await_count, 2)
