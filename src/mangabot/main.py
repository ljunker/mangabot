from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import cast

import aiohttp
import discord

from .config import MangaEntry, Settings, load_manga_entries, load_settings
from .mangapill import Chapter, MangapillClient
from .state import StateStore

LOGGER = logging.getLogger("mangabot")


class MangaBot(discord.Client):
    def __init__(self, settings: Settings, mangas: list[MangaEntry], state_store: StateStore) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self._settings = settings
        self._mangas = mangas
        self._state_store = state_store
        self._poll_task: asyncio.Task[None] | None = None
        self._http_session: aiohttp.ClientSession | None = None

    async def setup_hook(self) -> None:
        timeout = aiohttp.ClientTimeout(total=self._settings.request_timeout_seconds)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (compatible; Mangabot/0.1; "
                "+https://github.com/discord-python/discord.py)"
            )
        }
        self._http_session = aiohttp.ClientSession(timeout=timeout, headers=headers)
        self._poll_task = asyncio.create_task(self._poll_forever(), name="mangabot-poller")

    async def close(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task

        if self._http_session is not None:
            await self._http_session.close()

        await super().close()

    async def on_ready(self) -> None:
        user = self.user
        LOGGER.info("Logged in as %s (%s)", user, getattr(user, "id", "unknown"))

    async def _poll_forever(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self._check_once()
            except Exception:
                LOGGER.exception("Polling cycle failed.")
            await asyncio.sleep(self._settings.poll_interval_seconds)

    async def _check_once(self) -> None:
        forum_channel = await self._get_forum_channel()
        client = MangapillClient(self._require_http_session())

        for manga in self._mangas:
            try:
                feed = await client.fetch_feed(manga)
                await self._process_feed(forum_channel, manga, feed.chapters, feed.manga_title)
            except Exception:
                LOGGER.exception("Failed to process manga '%s'.", manga.short_name)

    async def _get_forum_channel(self) -> discord.ForumChannel:
        channel = self.get_channel(self._settings.forum_channel_id)
        if channel is None:
            channel = await self.fetch_channel(self._settings.forum_channel_id)

        if not isinstance(channel, discord.ForumChannel):
            raise TypeError(
                f"Configured channel {self._settings.forum_channel_id} is not a Discord forum channel."
            )

        return cast(discord.ForumChannel, channel)

    async def _process_feed(
        self,
        forum_channel: discord.ForumChannel,
        manga: MangaEntry,
        chapters: list[Chapter],
        manga_title: str,
    ) -> None:
        latest = chapters[0]
        last_seen = self._state_store.get_last_seen(manga.short_name)
        if last_seen is None:
            LOGGER.info(
                "Priming state for %s with latest chapter %s.",
                manga.short_name,
                latest.url,
            )
            self._state_store.set_last_seen(manga.short_name, latest.url)
            return

        unseen = self._collect_unseen_chapters(chapters, last_seen)
        if not unseen:
            LOGGER.debug("No new chapters for %s.", manga.short_name)
            return

        for chapter in reversed(unseen):
            await self._announce_chapter(forum_channel, manga, manga_title, chapter)
            self._state_store.set_last_seen(manga.short_name, chapter.url)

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
    ) -> None:
        thread_name = self._build_thread_name(manga.short_name, chapter.title)
        content = (
            f"**{manga_title}**\n"
            f"Source: {manga.url}\n"
            f"New chapter: {chapter.title}\n"
            f"Read: {chapter.url}"
        )
        await forum_channel.create_thread(name=thread_name, content=content)
        LOGGER.info("Announced %s -> %s", manga.short_name, chapter.title)

    def _build_thread_name(self, short_name: str, chapter_title: str) -> str:
        thread_name = f"[{short_name}] {chapter_title}"
        return thread_name[:100]

    def _require_http_session(self) -> aiohttp.ClientSession:
        if self._http_session is None:
            raise RuntimeError("HTTP session was not initialized.")
        return self._http_session


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> None:
    configure_logging()
    settings = load_settings()
    mangas = load_manga_entries(settings.manga_config_path)
    state_store = StateStore(settings.state_path)
    client = MangaBot(settings=settings, mangas=mangas, state_store=state_store)
    client.run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
