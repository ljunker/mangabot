from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AnnouncementRecord:  # pylint: disable=too-many-instance-attributes
    id: int
    scope_key: str
    guild_id: int | None
    short_name: str
    manga_title: str
    chapter_title: str
    chapter_url: str
    thread_id: int | None
    is_test: bool
    created_at: str


@dataclass(frozen=True, slots=True)
class BotRuntimeStatus:  # pylint: disable=too-many-instance-attributes
    started_at: str
    ready: bool
    configured_guild_count: int
    connected_guild_count: int
    poll_in_progress: bool
    last_poll_started_at: str | None
    last_poll_finished_at: str | None
    last_successful_poll_at: str | None
    last_poll_error: str | None
    last_announcement_at: str | None
