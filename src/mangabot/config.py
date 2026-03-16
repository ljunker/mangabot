from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import yaml


@dataclass(frozen=True, slots=True)
class WebSettings:
    host: str
    port: int
    session_secret: str
    discord_client_id: str
    discord_client_secret: str
    discord_oauth_redirect_uri: str


@dataclass(frozen=True, slots=True)
class Settings:  # pylint: disable=too-many-instance-attributes
    discord_token: str
    legacy_forum_channel_id: int | None
    manga_config_path: Path
    database_path: Path
    state_path: Path
    poll_interval_seconds: int
    request_timeout_seconds: int
    web: WebSettings | None


@dataclass(frozen=True, slots=True)
class MangaEntry:
    short_name: str
    url: str
    forum_tag_ids: list[int]


@dataclass(frozen=True, slots=True)
class ForumTagOption:
    id: int
    name: str
    moderated: bool


@dataclass(frozen=True, slots=True)
class ForumTagCatalog:
    tags: list[ForumTagOption]
    requires_tag: bool


@dataclass(frozen=True, slots=True)
class GuildConfig:
    scope_key: str
    guild_id: int | None
    forum_channel_id: int
    admin_channel_id: int | None
    mangas: list[MangaEntry]


def load_settings() -> Settings:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("DISCORD_BOT_TOKEN is required.")

    raw_channel_id = os.getenv("DISCORD_FORUM_CHANNEL_ID", "").strip()
    forum_channel_id: int | None = None
    if raw_channel_id:
        try:
            forum_channel_id = int(raw_channel_id)
        except ValueError as exc:
            raise ValueError("DISCORD_FORUM_CHANNEL_ID must be an integer.") from exc

    manga_config_path = Path(os.getenv("MANGA_CONFIG_PATH", "mangas.yaml")).expanduser()
    database_path = Path(os.getenv("DATABASE_PATH", "data/mangabot.db")).expanduser()
    state_path = Path(os.getenv("STATE_PATH", ".mangabot-state.json")).expanduser()
    poll_interval_seconds = _read_positive_int("POLL_INTERVAL_SECONDS", default=300)
    request_timeout_seconds = _read_positive_int("REQUEST_TIMEOUT_SECONDS", default=20)
    web_settings = _load_web_settings()

    return Settings(
        discord_token=token,
        legacy_forum_channel_id=forum_channel_id,
        manga_config_path=manga_config_path,
        database_path=database_path,
        state_path=state_path,
        poll_interval_seconds=poll_interval_seconds,
        request_timeout_seconds=request_timeout_seconds,
        web=web_settings,
    )


def load_bootstrap_guild_configs(config_path: Path, legacy_forum_channel_id: int | None) -> list[GuildConfig]:
    if not config_path.exists():
        return []

    with config_path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}

    if isinstance(payload, dict) and "guilds" in payload:
        return _load_multi_guild_configs(payload)

    mangas = _load_manga_entries_from_payload(payload)
    if legacy_forum_channel_id is None:
        raise ValueError(
            "DISCORD_FORUM_CHANNEL_ID is required when using the legacy single-guild manga config."
        )

    return [
        GuildConfig(
            scope_key=f"channel:{legacy_forum_channel_id}",
            guild_id=None,
            forum_channel_id=legacy_forum_channel_id,
            admin_channel_id=None,
            mangas=mangas,
        )
    ]


def _load_multi_guild_configs(payload: dict[object, object]) -> list[GuildConfig]:
    raw_guilds = payload.get("guilds", [])
    if not isinstance(raw_guilds, list):
        raise ValueError("'guilds' must be a list.")

    guild_configs: list[GuildConfig] = []
    seen_guild_ids: set[int] = set()
    seen_channel_ids: set[int] = set()
    for index, raw_guild in enumerate(raw_guilds, start=1):
        if not isinstance(raw_guild, dict):
            raise ValueError(f"Guild entry #{index} must be a mapping.")

        guild_id = _read_config_int(raw_guild.get("guild_id"), field_name="guild_id", context=f"Guild #{index}")
        forum_channel_id = _read_config_int(
            raw_guild.get("forum_channel_id"),
            field_name="forum_channel_id",
            context=f"Guild #{index}",
        )
        admin_channel_id = _read_optional_config_int(
            raw_guild.get("admin_channel_id"),
            field_name="admin_channel_id",
            context=f"Guild #{index}",
        )
        if guild_id in seen_guild_ids:
            raise ValueError(f"Duplicate guild_id: {guild_id}")
        if forum_channel_id in seen_channel_ids:
            raise ValueError(f"Duplicate forum_channel_id: {forum_channel_id}")

        guild_default_tag_ids = _parse_forum_tag_ids(
            raw_guild.get("forum_tag_ids", []),
            context=f"Guild #{index}",
        )
        mangas = _parse_manga_entries(
            raw_guild.get("mangas", []),
            context=f"Guild #{index}",
            default_forum_tag_ids=guild_default_tag_ids,
        )
        guild_configs.append(
            GuildConfig(
                scope_key=f"guild:{guild_id}",
                guild_id=guild_id,
                forum_channel_id=forum_channel_id,
                admin_channel_id=admin_channel_id,
                mangas=mangas,
            )
        )
        seen_guild_ids.add(guild_id)
        seen_channel_ids.add(forum_channel_id)

    if not guild_configs:
        raise ValueError("No guild entries found in the YAML config.")

    return guild_configs


def _load_manga_entries_from_payload(payload: object) -> list[MangaEntry]:
    raw_entries: object
    if isinstance(payload, list):
        raw_entries = payload
    elif isinstance(payload, dict):
        raw_entries = payload.get("mangas", [])
    else:
        raise ValueError("YAML config must be a list, a mapping with 'mangas', or a mapping with 'guilds'.")

    return _parse_manga_entries(raw_entries, context="Config", default_forum_tag_ids=[])


def _parse_manga_entries(
    raw_entries: object,
    *,
    context: str,
    default_forum_tag_ids: list[int],
) -> list[MangaEntry]:
    if not isinstance(raw_entries, list):
        raise ValueError(f"{context} 'mangas' must be a list.")

    entries: list[MangaEntry] = []
    seen_short_names: set[str] = set()
    for index, raw_entry in enumerate(raw_entries, start=1):
        if not isinstance(raw_entry, dict):
            raise ValueError(f"{context} manga entry #{index} must be a mapping.")

        short_name = str(raw_entry.get("short_name", "")).strip()
        url = str(raw_entry.get("url", "")).strip()
        forum_tag_ids = _parse_forum_tag_ids(
            raw_entry.get("forum_tag_ids", default_forum_tag_ids),
            context=f"{context} manga '{short_name or index}'",
        )
        if not short_name:
            raise ValueError(f"{context} manga entry #{index} is missing 'short_name'.")
        if not url:
            raise ValueError(f"{context} manga entry #{index} is missing 'url'.")
        if short_name in seen_short_names:
            raise ValueError(f"{context} has duplicate manga short_name: {short_name}")

        _validate_mangapill_url(url, short_name)
        entries.append(
            MangaEntry(
                short_name=short_name,
                url=url,
                forum_tag_ids=forum_tag_ids,
            )
        )
        seen_short_names.add(short_name)

    if not entries:
        raise ValueError(f"No manga entries found in {context.lower()}.")

    return entries


def _parse_forum_tag_ids(raw_entries: object, *, context: str) -> list[int]:
    if raw_entries in (None, ""):
        return []
    if not isinstance(raw_entries, list):
        raise ValueError(f"{context} 'forum_tag_ids' must be a list.")

    tag_ids: list[int] = []
    seen_tag_ids: set[int] = set()
    for index, raw_entry in enumerate(raw_entries, start=1):
        tag_id = _read_config_int(raw_entry, field_name="forum_tag_ids", context=f"{context} tag #{index}")
        if tag_id in seen_tag_ids:
            raise ValueError(f"{context} has duplicate forum_tag_id: {tag_id}")
        tag_ids.append(tag_id)
        seen_tag_ids.add(tag_id)
    return tag_ids


def _read_positive_int(name: str, *, default: int) -> int:
    raw_value = os.getenv(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer.") from exc
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero.")
    return value


def _load_web_settings() -> WebSettings | None:
    host = os.getenv("WEB_HOST", "0.0.0.0").strip()
    port = _read_positive_int("WEB_PORT", default=8080)
    session_secret = os.getenv("WEB_SESSION_SECRET", "").strip()
    client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
    client_secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("DISCORD_OAUTH_REDIRECT_URI", "").strip()

    configured_values = [session_secret, client_id, client_secret, redirect_uri]
    if not any(configured_values):
        return None

    if not all(configured_values):
        raise ValueError(
            "WEB_SESSION_SECRET, DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, and "
            "DISCORD_OAUTH_REDIRECT_URI must all be set to enable the web interface."
        )

    return WebSettings(
        host=host,
        port=port,
        session_secret=session_secret,
        discord_client_id=client_id,
        discord_client_secret=client_secret,
        discord_oauth_redirect_uri=redirect_uri,
    )


def _read_config_int(value: object, *, field_name: str, context: str) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{context} field '{field_name}' must be an integer.") from exc
    if parsed <= 0:
        raise ValueError(f"{context} field '{field_name}' must be greater than zero.")
    return parsed


def _read_optional_config_int(value: object, *, field_name: str, context: str) -> int | None:
    if value in (None, ""):
        return None
    return _read_config_int(value, field_name=field_name, context=context)


def validate_manga_entry(short_name: str, url: str) -> MangaEntry:
    normalized_short_name = short_name.strip()
    normalized_url = url.strip()
    if not normalized_short_name:
        raise ValueError("short_name is required.")
    if not normalized_url:
        raise ValueError("url is required.")

    _validate_mangapill_url(normalized_url, normalized_short_name)
    return MangaEntry(short_name=normalized_short_name, url=normalized_url, forum_tag_ids=[])


def _validate_mangapill_url(url: str, short_name: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"'{short_name}' URL must start with http:// or https://.")
    if parsed.netloc not in {"mangapill.com", "www.mangapill.com"}:
        raise ValueError(f"'{short_name}' URL must point to mangapill.com.")
