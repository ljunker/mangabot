from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import cast

import aiohttp
import discord
from discord import app_commands

from .config import GuildConfig, MangaEntry, Settings, load_settings
from .database import ConfigStore
from .mangapill import Chapter, MangaFeed, MangapillClient
from .state import StateStore
from .web import WebInterface

LOGGER = logging.getLogger("mangabot")


class MangaBot(discord.Client):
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
        self._register_app_commands()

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
            try:
                await self._check_once()
            except Exception:
                LOGGER.exception("Polling cycle failed.")
            await asyncio.sleep(self._settings.poll_interval_seconds)

    async def _check_once(self) -> None:
        client = MangapillClient(self._require_http_session())
        feed_cache: dict[str, MangaFeed] = {}
        channel_cache: dict[int, discord.ForumChannel] = {}
        guild_configs = [config for config in self._config_store.list_guild_configs() if config.mangas]

        for guild_config in guild_configs:
            try:
                forum_channel = await self._get_forum_channel(guild_config, channel_cache)
            except Exception:
                LOGGER.exception(
                    "Failed to resolve forum channel %s for scope '%s'.",
                    guild_config.forum_channel_id,
                    guild_config.scope_key,
                )
                continue

            for manga in guild_config.mangas:
                try:
                    feed = await self._fetch_feed(client, manga, feed_cache)
                    await self._process_feed(
                        guild_config.scope_key,
                        forum_channel,
                        manga,
                        feed.chapters,
                        feed.manga_title,
                    )
                except Exception:
                    LOGGER.exception(
                        "Failed to process manga '%s' for scope '%s'.",
                        manga.short_name,
                        guild_config.scope_key,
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
            mangas=[],
        )
        await self._get_forum_channel(guild_config, {})

    async def send_test_announcement(self, guild_id: int) -> None:
        guild_config = self._config_store.get_guild_config(guild_id)
        if guild_config is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")

        forum_channel = await self._get_forum_channel(guild_config, {})
        manga_title = "Test Manga"
        manga = MangaEntry(short_name="test", url="https://mangapill.com")
        chapter = Chapter(title="Test chapter", url=manga.url)
        if guild_config.mangas:
            manga = guild_config.mangas[0]
            try:
                feed = await self._fetch_feed(MangapillClient(self._require_http_session()), manga, {})
                manga_title = feed.manga_title
                chapter = feed.chapters[0]
            except Exception:
                LOGGER.exception(
                    "Failed to fetch live manga data for test announcement in guild %s; using fallback preview.",
                    guild_id,
                )
                manga_title = manga.short_name
                chapter = Chapter(title="Test chapter", url=manga.url)

        await self._announce_chapter(
            forum_channel,
            manga,
            manga_title=manga_title,
            chapter=chapter,
            is_test=True,
        )
        LOGGER.info("Sent test announcement for guild %s.", guild_id)

    async def _fetch_feed(
        self,
        client: MangapillClient,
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

    async def _process_feed(
        self,
        scope_key: str,
        forum_channel: discord.ForumChannel,
        manga: MangaEntry,
        chapters: list[Chapter],
        manga_title: str,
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
            await self._announce_chapter(forum_channel, manga, manga_title, chapter)
            self._state_store.set_last_seen(scope_key, manga.short_name, chapter.url)

    def _collect_unseen_chapters(self, chapters: list[Chapter], last_seen: str) -> list[Chapter]:
        unseen: list[Chapter] = []
        for chapter in chapters:
            if chapter.url == last_seen:
                return unseen
            unseen.append(chapter)

        # The previous chapter is no longer visible on the page. Announce only the latest
        # chapter to avoid spamming an entire catalog after state drift or a config reset.
        return chapters[:1]

    async def _announce_chapter(
        self,
        forum_channel: discord.ForumChannel,
        manga: MangaEntry,
        manga_title: str,
        chapter: Chapter,
        *,
        is_test: bool = False,
    ) -> None:
        thread_name = self._build_thread_name(manga.short_name, chapter.title, is_test=is_test)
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
        embed.set_footer(text="Mangabot test post" if is_test else "Mangabot")

        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Read Chapter", url=chapter.url))
        view.add_item(discord.ui.Button(label="Series Page", url=manga.url))

        await forum_channel.create_thread(
            name=thread_name,
            content="Test post" if is_test else None,
            embed=embed,
            view=view,
        )
        LOGGER.info("Announced %s -> %s%s", manga.short_name, "TEST " if is_test else "", chapter.title)

    def _build_thread_name(self, short_name: str, chapter_title: str, *, is_test: bool = False) -> str:
        prefix = "TEST | " if is_test else ""
        thread_name = f"{prefix}{short_name} - {chapter_title}"
        return thread_name[:100]

    def _require_http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None:
            raise RuntimeError("HTTP session was not initialized.")
        return self._http_session

    def get_connected_guild_ids(self) -> set[int]:
        return {guild.id for guild in self.guilds}

    def _register_app_commands(self) -> None:
        manga_group = app_commands.Group(
            name="manga",
            description="Manage manga bot configuration for this server.",
        )

        @manga_group.command(name="list", description="Show the current manga configuration for this server.")
        async def list_config(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await self._send_interaction_message(interaction, "This command can only be used in a server.")
                return

            await self._ensure_manage_guild(interaction)
            guild_config = self._config_store.get_guild_config(interaction.guild.id)
            if guild_config is None:
                await self._send_interaction_message(
                    interaction,
                    "No configuration yet. Set a forum channel first with `/manga set-channel`.",
                )
                return

            manga_lines = (
                "\n".join(f"- `{manga.short_name}` -> {manga.url}" for manga in guild_config.mangas)
                if guild_config.mangas
                else "No mangas configured yet."
            )
            message = (
                f"Forum channel: <#{guild_config.forum_channel_id}>\n"
                f"Mangas:\n{manga_lines}"
            )
            await self._send_interaction_message(interaction, message)

        @manga_group.command(name="set-channel", description="Set the forum channel used for announcements.")
        @app_commands.describe(channel="The Discord forum channel where new chapter posts should be created.")
        async def set_channel(
            interaction: discord.Interaction,
            channel: discord.ForumChannel,
        ) -> None:
            if interaction.guild is None:
                await self._send_interaction_message(interaction, "This command can only be used in a server.")
                return

            await self._ensure_manage_guild(interaction)
            try:
                await self.validate_forum_channel_assignment(interaction.guild.id, channel.id)
                self._config_store.upsert_guild_config(interaction.guild.id, channel.id)
            except Exception as exc:
                await self._send_interaction_message(interaction, str(exc))
                return

            await self._send_interaction_message(
                interaction,
                f"Forum channel set to {channel.mention}.",
            )

        @manga_group.command(name="add", description="Add or update a manga feed for this server.")
        @app_commands.describe(short_name="Short identifier, for example one-piece.", url="Mangapill series URL.")
        async def add_manga(interaction: discord.Interaction, short_name: str, url: str) -> None:
            if interaction.guild is None:
                await self._send_interaction_message(interaction, "This command can only be used in a server.")
                return

            await self._ensure_manage_guild(interaction)
            try:
                self._config_store.add_manga(interaction.guild.id, short_name, url)
            except Exception as exc:
                await self._send_interaction_message(interaction, str(exc))
                return

            await self._send_interaction_message(
                interaction,
                f"Saved manga `{short_name}` for this server.",
            )

        @manga_group.command(name="remove", description="Remove a manga feed from this server.")
        @app_commands.describe(short_name="Short identifier of the manga to remove.")
        async def remove_manga(interaction: discord.Interaction, short_name: str) -> None:
            if interaction.guild is None:
                await self._send_interaction_message(interaction, "This command can only be used in a server.")
                return

            await self._ensure_manage_guild(interaction)
            self._config_store.remove_manga(interaction.guild.id, short_name)
            await self._send_interaction_message(
                interaction,
                f"Removed manga `{short_name}` from this server.",
            )

        @remove_manga.autocomplete("short_name")
        async def autocomplete_manga_short_name(
            interaction: discord.Interaction,
            current: str,
        ) -> list[app_commands.Choice[str]]:
            if interaction.guild is None:
                return []

            guild_config = self._config_store.get_guild_config(interaction.guild.id)
            if guild_config is None:
                return []

            current_lower = current.lower()
            return [
                app_commands.Choice(name=manga.short_name, value=manga.short_name)
                for manga in guild_config.mangas
                if current_lower in manga.short_name.lower()
            ][:25]

        @manga_group.command(name="test", description="Send a test post to the configured forum channel.")
        async def test_manga(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                await self._send_interaction_message(interaction, "This command can only be used in a server.")
                return

            await self._ensure_manage_guild(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self.send_test_announcement(interaction.guild.id)
            except Exception as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return

            await interaction.followup.send("Test post sent.", ephemeral=True)

        self.tree.add_command(manga_group)

        @self.tree.error
        async def on_app_command_error(
            interaction: discord.Interaction,
            error: app_commands.AppCommandError,
        ) -> None:
            if isinstance(error, app_commands.CheckFailure):
                await self._send_interaction_message(interaction, str(error))
                return
            LOGGER.exception("Slash command failed.", exc_info=error)
            await self._send_interaction_message(
                interaction,
                "The command failed. Check the bot logs for details.",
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

    async def _send_interaction_message(self, interaction: discord.Interaction, content: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=True)
            return
        await interaction.response.send_message(content, ephemeral=True)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> None:
    configure_logging()
    settings = load_settings()
    config_store = ConfigStore(settings.database_path)
    imported_count = config_store.bootstrap_from_file(
        settings.manga_config_path,
        legacy_forum_channel_id=settings.legacy_forum_channel_id,
    )
    if imported_count:
        LOGGER.info("Imported %d guild configuration(s) from %s.", imported_count, settings.manga_config_path)

    guild_configs = config_store.list_guild_configs()
    legacy_scope = next((config.scope_key for config in guild_configs if config.guild_id is None), None)
    state_store = StateStore(settings.state_path, legacy_scope=legacy_scope)
    client = MangaBot(settings=settings, config_store=config_store, state_store=state_store)
    try:
        client.run(settings.discord_token, log_handler=None)
    finally:
        config_store.close()


if __name__ == "__main__":
    main()
