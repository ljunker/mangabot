from __future__ import annotations

import asyncio
import contextlib
import io
import logging
from datetime import UTC, datetime
from typing import cast

import aiohttp
import discord
from discord import app_commands
from PIL import Image, UnidentifiedImageError

from .bot_commands import register_app_commands
from .command_rights import normalize_managed_command_name
from .config import ForumTagCatalog, ForumTagOption, GuildConfig, MangaEntry, Settings
from .database import ConfigStore
from .feed import Chapter, FeedClient, MangaFeed
from .models import BotRuntimeStatus
from .source_support import build_feed_client
from .state import StateStore
from .web import WebInterface

LOGGER = logging.getLogger("mangabot")
POST_IMAGE_MAX_SIZE = (500, 500)
POST_IMAGE_JPEG_QUALITY = 80


class MangaBot(discord.Client):  # pylint: disable=too-many-instance-attributes
    def __init__(
        self,
        settings: Settings,
        config_store: ConfigStore,
        state_store: StateStore,
    ) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self._settings = settings
        self._config_store = config_store
        self._state_store = state_store
        self.tree = app_commands.CommandTree(self)
        self._poll_task: asyncio.Task[None] | None = None
        self._http_session: aiohttp.ClientSession | None = None
        self._web_interface: WebInterface | None = None
        self._commands_synced = False
        self._started_at = self._iso_utc_now()
        self._poll_in_progress = False
        self._last_poll_started_at: str | None = None
        self._last_poll_finished_at: str | None = None
        self._last_successful_poll_at: str | None = None
        self._last_poll_error: str | None = None
        self._last_announcement_at: str | None = None
        register_app_commands(self)

    async def setup_hook(self) -> None:
        timeout = aiohttp.ClientTimeout(total=self._settings.request_timeout_seconds)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (compatible; Mangabot/0.1; "
                "+https://github.com/discord-python/discord.py)"
            )
        }
        self._http_session = aiohttp.ClientSession(timeout=timeout, headers=headers)
        if self._settings.web is not None:
            self._web_interface = WebInterface(
                self._settings.web,
                self._config_store,
                self._http_session,
                get_bot_guild_ids=self.get_connected_guild_ids,
                get_runtime_status=self.get_runtime_status,
                list_forum_tags=self.list_forum_tags,
                validate_admin_channel=self.validate_admin_channel_assignment,
                validate_forum_channel=self.validate_forum_channel_assignment,
                send_test_announcement=self.send_test_announcement,
            )
            await self._web_interface.start()
        self._poll_task = asyncio.create_task(self._poll_forever(), name="mangabot-poller")

    async def close(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task

        if self._web_interface is not None:
            await self._web_interface.close()

        if self._http_session is not None:
            await self._http_session.close()

        await super().close()

    async def on_ready(self) -> None:
        user = self.user
        LOGGER.info(
            "Logged in as %s (%s); managing %d configured guild target(s).",
            user,
            getattr(user, "id", "unknown"),
            len(self._config_store.list_guild_configs()),
        )
        if not self._commands_synced:
            await self._sync_app_commands()
            self._commands_synced = True
        if self._settings.web is not None:
            LOGGER.info(
                "Web control panel listening on http://%s:%s",
                self._settings.web.host,
                self._settings.web.port,
            )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._sync_guild_app_commands(guild)

    async def _poll_forever(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            self._poll_in_progress = True
            self._last_poll_started_at = self._iso_utc_now()
            try:
                await self._check_once()
                self._last_successful_poll_at = self._iso_utc_now()
                self._last_poll_error = None
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self._last_poll_error = f"Polling cycle failed: {exc}"
                LOGGER.exception("Polling cycle failed.")
                await self._notify_global_error(f"Polling cycle failed: {exc}")
            finally:
                self._poll_in_progress = False
                self._last_poll_finished_at = self._iso_utc_now()
            await asyncio.sleep(self._settings.poll_interval_seconds)

    async def _check_once(self) -> None:
        feed_cache: dict[str, MangaFeed] = {}
        chapter_image_cache: dict[str, str | None] = {}
        channel_cache: dict[int, discord.ForumChannel] = {}
        admin_channel_cache: dict[int, discord.TextChannel] = {}
        guild_configs = [config for config in self._config_store.list_guild_configs() if config.mangas]

        for guild_config in guild_configs:
            try:
                forum_channel = await self._get_forum_channel(guild_config, channel_cache)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                LOGGER.exception(
                    "Failed to resolve forum channel %s for scope '%s'.",
                    guild_config.forum_channel_id,
                    guild_config.scope_key,
                )
                await self._notify_guild_error(
                    guild_config,
                    "Forum channel error",
                    f"Failed to resolve configured forum channel `{guild_config.forum_channel_id}`: {exc}",
                    admin_channel_cache=admin_channel_cache,
                )
                continue

            for manga in guild_config.mangas:
                try:
                    client = self._get_feed_client(manga)
                    feed = await self._fetch_feed(client, manga, feed_cache)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    LOGGER.exception(
                        "Failed to poll manga '%s' for scope '%s'.",
                        manga.short_name,
                        guild_config.scope_key,
                    )
                    await self._notify_guild_error(
                        guild_config,
                        f"Manga polling error: {manga.short_name}",
                        f"Polling failed for manga `{manga.short_name}`: {self._format_exception_for_admin(exc)}",
                        admin_channel_cache=admin_channel_cache,
                    )
                    continue

                try:
                    await self._process_feed(
                        client,
                        guild_config.scope_key,
                        forum_channel,
                        manga,
                        feed.chapters,
                        feed.manga_title,
                        feed.cover_image_url,
                        chapter_image_cache,
                    )
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    LOGGER.exception(
                        "Failed to post manga '%s' for scope '%s'.",
                        manga.short_name,
                        guild_config.scope_key,
                    )
                    await self._notify_guild_error(
                        guild_config,
                        f"Manga posting error: {manga.short_name}",
                        f"Posting failed for manga `{manga.short_name}`: {self._format_exception_for_admin(exc)}",
                        admin_channel_cache=admin_channel_cache,
                    )

    async def _get_forum_channel(
        self,
        guild_config: GuildConfig,
        channel_cache: dict[int, discord.ForumChannel],
    ) -> discord.ForumChannel:
        cached_channel = channel_cache.get(guild_config.forum_channel_id)
        if cached_channel is not None:
            return cached_channel

        channel = self.get_channel(guild_config.forum_channel_id)
        if channel is None:
            channel = await self.fetch_channel(guild_config.forum_channel_id)

        if not isinstance(channel, discord.ForumChannel):
            raise TypeError(
                f"Configured channel {guild_config.forum_channel_id} is not a Discord forum channel."
            )

        forum_channel = cast(discord.ForumChannel, channel)
        if guild_config.guild_id is not None and forum_channel.guild.id != guild_config.guild_id:
            raise ValueError(
                f"Configured channel {guild_config.forum_channel_id} belongs to guild "
                f"{forum_channel.guild.id}, expected {guild_config.guild_id}."
            )

        channel_cache[guild_config.forum_channel_id] = forum_channel
        return forum_channel

    async def validate_forum_channel_assignment(self, guild_id: int, forum_channel_id: int) -> None:
        guild_config = GuildConfig(
            scope_key=f"guild:{guild_id}",
            guild_id=guild_id,
            forum_channel_id=forum_channel_id,
            admin_channel_id=None,
            mangas=[],
        )
        await self._get_forum_channel(guild_config, {})

    async def validate_admin_channel_assignment(self, guild_id: int, admin_channel_id: int) -> None:
        guild_config = GuildConfig(
            scope_key=f"guild:{guild_id}",
            guild_id=guild_id,
            forum_channel_id=1,
            admin_channel_id=admin_channel_id,
            mangas=[],
        )
        await self._get_admin_channel(guild_config, {})

    async def list_forum_tags(self, guild_id: int, forum_channel_id: int) -> ForumTagCatalog:
        guild_config = GuildConfig(
            scope_key=f"guild:{guild_id}",
            guild_id=guild_id,
            forum_channel_id=forum_channel_id,
            admin_channel_id=None,
            mangas=[],
        )
        forum_channel = await self._get_forum_channel(guild_config, {})
        return ForumTagCatalog(
            tags=[
                ForumTagOption(id=tag.id, name=tag.name, moderated=tag.moderated)
                for tag in forum_channel.available_tags
            ],
            requires_tag=forum_channel.flags.require_tag,
        )

    async def send_test_announcement(self, guild_id: int) -> None:
        guild_config = self._config_store.get_guild_config(guild_id)
        if guild_config is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")

        forum_channel = await self._get_forum_channel(guild_config, {})
        manga_title = "Test Manga"
        cover_image_url: str | None = None
        chapter_image_url: str | None = None
        manga = MangaEntry(short_name="test", url="https://example.com", forum_tag_ids=[])
        chapter = Chapter(title="Test chapter", url=manga.url)
        if guild_config.mangas:
            manga = guild_config.mangas[0]
            try:
                client = self._get_feed_client(manga)
                feed = await self._fetch_feed(client, manga, {})
                manga_title = feed.manga_title
                cover_image_url = feed.cover_image_url
                chapter = feed.chapters[0]
                chapter_image_url = await self._fetch_chapter_image_url(client, chapter, {})
            except Exception:  # pylint: disable=broad-exception-caught
                LOGGER.exception(
                    "Failed to fetch live manga data for test announcement in guild %s; using fallback preview.",
                    guild_id,
                )
                manga_title = manga.short_name
                chapter = Chapter(title="Test chapter", url=manga.url)

        await self._announce_chapter(
            guild_config.scope_key,
            guild_config.guild_id or forum_channel.guild.id,
            forum_channel,
            manga,
            manga_title=manga_title,
            chapter_image_url=chapter_image_url,
            cover_image_url=cover_image_url,
            chapter=chapter,
            is_test=True,
        )
        LOGGER.info("Sent test announcement for guild %s.", guild_id)

    async def _fetch_feed(
        self,
        client: FeedClient,
        manga: MangaEntry,
        feed_cache: dict[str, MangaFeed],
    ) -> MangaFeed:
        cache_key = manga.url.rstrip("/")
        feed = feed_cache.get(cache_key)
        if feed is not None:
            return feed

        feed = await client.fetch_feed(manga)
        feed_cache[cache_key] = feed
        return feed

    # Pylint counts each feed attribute and cache separately here, but this helper
    # is intentionally shaped around one poll cycle.
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    async def _process_feed(
        self,
        client: FeedClient,
        scope_key: str,
        forum_channel: discord.ForumChannel,
        manga: MangaEntry,
        chapters: list[Chapter],
        manga_title: str,
        cover_image_url: str | None,
        chapter_image_cache: dict[str, str | None],
    ) -> None:
        latest = chapters[0]
        last_seen = self._state_store.get_last_seen(scope_key, manga.short_name)
        if last_seen is None:
            LOGGER.info(
                "Priming state for %s in %s with latest chapter %s.",
                manga.short_name,
                scope_key,
                latest.url,
            )
            self._state_store.set_last_seen(scope_key, manga.short_name, latest.url)
            return

        unseen = self._collect_unseen_chapters(chapters, last_seen)
        if not unseen:
            LOGGER.debug("No new chapters for %s in %s.", manga.short_name, scope_key)
            return

        for chapter in reversed(unseen):
            chapter_image_url = await self._fetch_chapter_image_url(client, chapter, chapter_image_cache)
            await self._announce_chapter(
                scope_key,
                forum_channel.guild.id,
                forum_channel,
                manga,
                manga_title,
                chapter_image_url,
                cover_image_url,
                chapter,
            )
            self._state_store.set_last_seen(scope_key, manga.short_name, chapter.url)

    async def _fetch_chapter_image_url(
        self,
        client: FeedClient,
        chapter: Chapter,
        chapter_image_cache: dict[str, str | None],
    ) -> str | None:
        cache_key = chapter.url.rstrip("/")
        cached_image_url = chapter_image_cache.get(cache_key)
        if cache_key in chapter_image_cache:
            return cached_image_url

        image_url = await client.fetch_chapter_image_url(chapter)
        chapter_image_cache[cache_key] = image_url
        return image_url

    def _get_feed_client(self, manga: MangaEntry) -> FeedClient:
        return build_feed_client(self._require_http_session(), manga.url)

    @staticmethod
    def _format_exception_for_admin(exc: Exception) -> str:
        message = str(exc).strip()
        return message if message else exc.__class__.__name__

    def _collect_unseen_chapters(self, chapters: list[Chapter], last_seen: str) -> list[Chapter]:
        unseen: list[Chapter] = []
        for chapter in chapters:
            if chapter.url == last_seen:
                return unseen
            unseen.append(chapter)

        # The previous chapter is no longer visible on the page. Announce only the latest
        # chapter to avoid spamming an entire catalog after state drift or a config reset.
        return chapters[:1]

    async def _announce_chapter(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        scope_key: str,
        guild_id: int | None,
        forum_channel: discord.ForumChannel,
        manga: MangaEntry,
        manga_title: str,
        chapter_image_url: str | None,
        cover_image_url: str | None,
        chapter: Chapter,
        *,
        is_test: bool = False,
    ) -> None:
        thread_name = self._build_thread_name(manga.short_name, chapter.title, is_test=is_test)
        applied_tags = self._resolve_forum_tags(forum_channel, manga.forum_tag_ids)
        image_file = await self._build_post_image_file(
            chapter_image_url=chapter_image_url,
            chapter=chapter,
            cover_image_url=cover_image_url,
            manga=manga,
        )
        embed = discord.Embed(
            title=f"{'TEST | ' if is_test else ''}{manga_title}",
            url=chapter.url,
            description=(
                "This is a preview of future release posts."
                if is_test
                else "A new chapter is available."
            ),
            colour=discord.Colour.orange() if is_test else discord.Colour.red(),
            timestamp=datetime.now(UTC),
        )
        embed.add_field(name="Chapter", value=chapter.title, inline=False)
        embed.add_field(name="Read", value=f"[Open chapter]({chapter.url})", inline=True)
        embed.add_field(name="Series", value=f"[Series page]({manga.url})", inline=True)
        if image_file is not None:
            embed.set_image(url=f"attachment://{image_file.filename}")
        embed.set_footer(text="Mangabot test post" if is_test else "Mangabot")

        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Read Chapter", url=chapter.url))
        view.add_item(discord.ui.Button(label="Series Page", url=manga.url))

        thread_result = await forum_channel.create_thread(
            name=thread_name,
            content="Test post" if is_test else None,
            embed=embed,
            file=image_file if image_file is not None else discord.utils.MISSING,
            applied_tags=applied_tags,
            view=view,
        )
        thread_id = self._extract_thread_id(thread_result)
        self._config_store.record_announcement(
            scope_key=scope_key,
            guild_id=guild_id,
            short_name=manga.short_name,
            manga_title=manga_title,
            chapter_title=chapter.title,
            chapter_url=chapter.url,
            thread_id=thread_id,
            is_test=is_test,
        )
        self._last_announcement_at = self._iso_utc_now()
        LOGGER.info("Announced %s -> %s%s", manga.short_name, "TEST " if is_test else "", chapter.title)

    def _build_thread_name(self, short_name: str, chapter_title: str, *, is_test: bool = False) -> str:
        prefix = "TEST | " if is_test else ""
        thread_name = f"{prefix}{short_name} - {chapter_title}"
        return thread_name[:100]

    def _require_http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None:
            raise RuntimeError("HTTP session was not initialized.")
        return self._http_session

    async def _build_post_image_file(
        self,
        chapter_image_url: str | None,
        *,
        chapter: Chapter,
        cover_image_url: str | None,
        manga: MangaEntry,
    ) -> discord.File | None:
        if chapter_image_url is None and cover_image_url is None:
            return None

        image_file = await self._build_image_file(chapter_image_url, referer_url=chapter.url)
        if image_file is not None:
            return image_file
        return await self._build_image_file(cover_image_url, referer_url=manga.url)

    async def _build_image_file(
        self,
        image_url: str | None,
        *,
        referer_url: str,
    ) -> discord.File | None:
        if not image_url:
            return None

        try:
            async with self._require_http_session().get(
                image_url,
                headers={
                    "Referer": referer_url,
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
            ) as response:
                response.raise_for_status()
                payload = await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            LOGGER.exception("Failed to download post image from %s.", image_url)
            return None

        if not payload:
            return None

        compressed_payload = self._compress_post_image(payload, image_url)
        if compressed_payload is None:
            return None
        return discord.File(io.BytesIO(compressed_payload), filename="cover.jpg")

    def _compress_post_image(self, payload: bytes, image_url: str) -> bytes | None:
        try:
            with Image.open(io.BytesIO(payload)) as image:
                image.thumbnail(POST_IMAGE_MAX_SIZE, Image.Resampling.LANCZOS)
                compressed = io.BytesIO()
                self._prepare_jpeg_image(image).save(
                    compressed,
                    format="JPEG",
                    quality=POST_IMAGE_JPEG_QUALITY,
                    optimize=True,
                )
        except (OSError, UnidentifiedImageError, ValueError):
            LOGGER.exception("Failed to compress post image from %s.", image_url)
            return None

        return compressed.getvalue()

    @staticmethod
    def _prepare_jpeg_image(image: Image.Image) -> Image.Image:
        rgba_image = image.convert("RGBA")
        jpeg_image = Image.new("RGB", rgba_image.size, "white")
        jpeg_image.paste(rgba_image, mask=rgba_image.getchannel("A"))
        return jpeg_image

    async def _get_admin_channel(
        self,
        guild_config: GuildConfig,
        channel_cache: dict[int, discord.TextChannel],
    ) -> discord.TextChannel:
        if guild_config.admin_channel_id is None:
            raise ValueError("No admin channel configured for this guild.")

        cached_channel = channel_cache.get(guild_config.admin_channel_id)
        if cached_channel is not None:
            return cached_channel

        channel = self.get_channel(guild_config.admin_channel_id)
        if channel is None:
            channel = await self.fetch_channel(guild_config.admin_channel_id)

        if not isinstance(channel, discord.TextChannel):
            raise TypeError(
                f"Configured admin channel {guild_config.admin_channel_id} is not a Discord text channel."
            )

        text_channel = cast(discord.TextChannel, channel)
        if guild_config.guild_id is not None and text_channel.guild.id != guild_config.guild_id:
            raise ValueError(
                f"Configured admin channel {guild_config.admin_channel_id} belongs to guild "
                f"{text_channel.guild.id}, expected {guild_config.guild_id}."
            )

        permissions = text_channel.permissions_for(text_channel.guild.me) if text_channel.guild.me is not None else None
        if permissions is not None and not permissions.send_messages:
            raise PermissionError(
                f"Bot cannot send messages to configured admin channel {guild_config.admin_channel_id}."
            )

        channel_cache[guild_config.admin_channel_id] = text_channel
        return text_channel

    def _resolve_forum_tags(
        self,
        forum_channel: discord.ForumChannel,
        forum_tag_ids: list[int],
    ) -> list[discord.ForumTag]:
        available_tags = {tag.id: tag for tag in forum_channel.available_tags}
        resolved_tags: list[discord.ForumTag] = []
        missing_tag_ids: list[str] = []

        for tag_id in sorted(set(forum_tag_ids)):
            tag = available_tags.get(tag_id)
            if tag is None:
                missing_tag_ids.append(str(tag_id))
                continue
            resolved_tags.append(tag)

        if missing_tag_ids:
            raise ValueError(
                "Configured forum tags no longer exist in this channel: "
                + ", ".join(missing_tag_ids)
            )
        if forum_channel.flags.require_tag and not resolved_tags:
            raise ValueError("This forum channel requires at least one configured tag.")
        return resolved_tags

    def _format_forum_tag_names(
        self,
        forum_channel: discord.ForumChannel,
        forum_tag_ids: list[int],
    ) -> str:
        if not forum_tag_ids:
            return "None"

        available_tags = {tag.id: tag.name for tag in forum_channel.available_tags}
        labels = []
        for tag_id in forum_tag_ids:
            tag_name = available_tags.get(tag_id)
            if tag_name is None:
                labels.append(f"`missing:{tag_id}`")
            else:
                labels.append(f"`{tag_name}`")
        return ", ".join(labels)

    def get_connected_guild_ids(self) -> set[int]:
        return {guild.id for guild in self.guilds}

    @property
    def config_store(self) -> ConfigStore:
        return self._config_store

    async def ensure_manage_guild(self, interaction: discord.Interaction) -> None:
        await self._ensure_manage_guild(interaction)

    async def ensure_command_access(self, interaction: discord.Interaction, command_name: str) -> None:
        await self._ensure_command_access(interaction, command_name)

    async def send_interaction_message(self, interaction: discord.Interaction, content: str) -> None:
        await self._send_interaction_message(interaction, content)

    async def get_forum_channel(self, guild_config: GuildConfig) -> discord.ForumChannel:
        return await self._get_forum_channel(guild_config, {})

    def format_forum_tag_names(
        self,
        forum_channel: discord.ForumChannel,
        forum_tag_ids: list[int],
    ) -> str:
        return self._format_forum_tag_names(forum_channel, forum_tag_ids)

    def match_forum_tags_by_name(
        self,
        forum_channel: discord.ForumChannel,
        raw_tag_names: list[str | None],
    ) -> list[discord.ForumTag]:
        return self._match_forum_tags_by_name(forum_channel, raw_tag_names)

    async def autocomplete_forum_tags(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await self._autocomplete_forum_tags(interaction, current)

    def get_manga_entry(self, guild_config: GuildConfig, short_name: str) -> MangaEntry:
        return self._get_manga_entry(guild_config, short_name)

    async def _notify_guild_error(
        self,
        guild_config: GuildConfig,
        title: str,
        detail: str,
        *,
        admin_channel_cache: dict[int, discord.TextChannel] | None = None,
    ) -> None:
        if guild_config.admin_channel_id is None:
            return
        cache = admin_channel_cache if admin_channel_cache is not None else {}
        try:
            admin_channel = await self._get_admin_channel(guild_config, cache)
            lines = [
                f"**Mangabot error:** {title}",
                f"Guild: `{guild_config.guild_id or guild_config.scope_key}`",
                detail,
            ]
            message = "\n".join(lines)
            await admin_channel.send(message[:2000])
        except Exception:  # pylint: disable=broad-exception-caught
            LOGGER.exception(
                "Failed to send admin error notification to channel %s for scope '%s'.",
                guild_config.admin_channel_id,
                guild_config.scope_key,
            )

    async def _notify_global_error(self, detail: str) -> None:
        admin_channel_cache: dict[int, discord.TextChannel] = {}
        seen_channel_ids: set[int] = set()
        for guild_config in self._config_store.list_guild_configs():
            if guild_config.admin_channel_id is None or guild_config.admin_channel_id in seen_channel_ids:
                continue
            seen_channel_ids.add(guild_config.admin_channel_id)
            await self._notify_guild_error(
                guild_config,
                "Global polling error",
                detail,
                admin_channel_cache=admin_channel_cache,
            )

    def get_runtime_status(self) -> BotRuntimeStatus:
        return BotRuntimeStatus(
            started_at=self._started_at,
            ready=self.is_ready(),
            configured_guild_count=len(self._config_store.list_guild_configs()),
            connected_guild_count=len(self.guilds),
            poll_in_progress=self._poll_in_progress,
            last_poll_started_at=self._last_poll_started_at,
            last_poll_finished_at=self._last_poll_finished_at,
            last_successful_poll_at=self._last_successful_poll_at,
            last_poll_error=self._last_poll_error,
            last_announcement_at=self._last_announcement_at,
        )

    async def _sync_app_commands(self) -> None:
        synced_guilds = 0
        for guild in self.guilds:
            await self._sync_guild_app_commands(guild)
            synced_guilds += 1
        LOGGER.info("Synced slash commands to %d guild(s).", synced_guilds)

    async def _sync_guild_app_commands(self, guild: discord.Guild) -> None:
        self.tree.clear_commands(guild=guild)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)

    async def _ensure_manage_guild(self, interaction: discord.Interaction) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member):
            raise app_commands.CheckFailure("This command can only be used in a server.")

        permissions = member.guild_permissions
        if permissions.administrator or permissions.manage_guild:
            return

        raise app_commands.CheckFailure("You need Manage Server or Administrator permission to use this command.")

    async def _ensure_command_access(self, interaction: discord.Interaction, command_name: str) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member):
            raise app_commands.CheckFailure("This command can only be used in a server.")

        permissions = member.guild_permissions
        if permissions.administrator or permissions.manage_guild:
            return

        if interaction.guild is None:
            raise app_commands.CheckFailure("This command can only be used in a server.")

        normalized_command_name = normalize_managed_command_name(command_name)
        guild_config = self._config_store.get_guild_config(interaction.guild.id)
        configured_role_ids = guild_config.command_role_ids.get(normalized_command_name, []) if guild_config is not None else []
        member_role_ids = {role.id for role in getattr(member, "roles", [])}
        if member_role_ids.intersection(configured_role_ids):
            return

        raise app_commands.CheckFailure(
            "You need Manage Server, Administrator, or a configured command role to use this command."
        )

    async def _send_interaction_message(self, interaction: discord.Interaction, content: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=True)
            return
        await interaction.response.send_message(content, ephemeral=True)

    def _match_forum_tags_by_name(
        self,
        forum_channel: discord.ForumChannel,
        raw_tag_names: list[str | None],
    ) -> list[discord.ForumTag]:
        available_tags = {tag.name.casefold(): tag for tag in forum_channel.available_tags}
        selected_tags: list[discord.ForumTag] = []
        seen_tag_ids: set[int] = set()

        for raw_tag_name in raw_tag_names:
            tag_name = (raw_tag_name or "").strip()
            if not tag_name:
                continue
            tag = available_tags.get(tag_name.casefold())
            if tag is None:
                raise ValueError(f"Unknown forum tag: {tag_name}")
            if tag.id in seen_tag_ids:
                continue
            selected_tags.append(tag)
            seen_tag_ids.add(tag.id)

        if forum_channel.flags.require_tag and not selected_tags:
            raise ValueError("This forum channel requires at least one configured tag.")
        return selected_tags

    async def _autocomplete_forum_tags(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []

        guild_config = self._config_store.get_guild_config(interaction.guild.id)
        if guild_config is None:
            return []

        try:
            forum_channel = await self._get_forum_channel(guild_config, {})
        except (discord.HTTPException, PermissionError, TypeError, ValueError, RuntimeError):
            return []

        current_name = current.strip().casefold()
        return [
            app_commands.Choice(name=tag.name, value=tag.name)
            for tag in forum_channel.available_tags
            if current_name in tag.name.casefold()
        ][:25]

    def _get_manga_entry(self, guild_config: GuildConfig, short_name: str) -> MangaEntry:
        normalized_short_name = short_name.strip()
        for manga in guild_config.mangas:
            if manga.short_name == normalized_short_name:
                return manga
        raise ValueError(f"Unknown manga: {normalized_short_name}")

    def _extract_thread_id(self, thread_result: object) -> int | None:
        thread = getattr(thread_result, "thread", None)
        if thread is None and isinstance(thread_result, discord.Thread):
            thread = thread_result
        if thread is None and isinstance(thread_result, tuple) and thread_result:
            first = thread_result[0]
            if isinstance(first, discord.Thread):
                thread = first
        thread_id = getattr(thread, "id", None)
        return int(thread_id) if thread_id is not None else None

    def _iso_utc_now(self) -> str:
        return datetime.now(UTC).isoformat()
