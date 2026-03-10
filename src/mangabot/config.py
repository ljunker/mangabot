from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import yaml


@dataclass(frozen=True, slots=True)
class Settings:
    discord_token: str
    forum_channel_id: int
    manga_config_path: Path
    state_path: Path
    poll_interval_seconds: int
    request_timeout_seconds: int


@dataclass(frozen=True, slots=True)
class MangaEntry:
    short_name: str
    url: str


def load_settings() -> Settings:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("DISCORD_BOT_TOKEN is required.")

    raw_channel_id = os.getenv("DISCORD_FORUM_CHANNEL_ID", "").strip()
    if not raw_channel_id:
        raise ValueError("DISCORD_FORUM_CHANNEL_ID is required.")

    try:
        forum_channel_id = int(raw_channel_id)
    except ValueError as exc:
        raise ValueError("DISCORD_FORUM_CHANNEL_ID must be an integer.") from exc

    manga_config_path = Path(os.getenv("MANGA_CONFIG_PATH", "mangas.yaml")).expanduser()
    state_path = Path(os.getenv("STATE_PATH", ".mangabot-state.json")).expanduser()
    poll_interval_seconds = _read_positive_int("POLL_INTERVAL_SECONDS", default=300)
    request_timeout_seconds = _read_positive_int("REQUEST_TIMEOUT_SECONDS", default=20)

    return Settings(
        discord_token=token,
        forum_channel_id=forum_channel_id,
        manga_config_path=manga_config_path,
        state_path=state_path,
        poll_interval_seconds=poll_interval_seconds,
        request_timeout_seconds=request_timeout_seconds,
    )


def load_manga_entries(config_path: Path) -> list[MangaEntry]:
    if not config_path.exists():
        raise FileNotFoundError(f"Manga config file not found: {config_path}")

    with config_path.open("r", encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}

    raw_entries: object
    if isinstance(payload, list):
        raw_entries = payload
    elif isinstance(payload, dict):
        raw_entries = payload.get("mangas", [])
    else:
        raise ValueError("YAML config must be a list or a mapping with a 'mangas' key.")

    if not isinstance(raw_entries, list):
        raise ValueError("'mangas' must be a list.")

    entries: list[MangaEntry] = []
    seen_short_names: set[str] = set()
    for index, raw_entry in enumerate(raw_entries, start=1):
        if not isinstance(raw_entry, dict):
            raise ValueError(f"Manga entry #{index} must be a mapping.")

        short_name = str(raw_entry.get("short_name", "")).strip()
        url = str(raw_entry.get("url", "")).strip()
        if not short_name:
            raise ValueError(f"Manga entry #{index} is missing 'short_name'.")
        if not url:
            raise ValueError(f"Manga entry #{index} is missing 'url'.")
        if short_name in seen_short_names:
            raise ValueError(f"Duplicate manga short_name: {short_name}")

        _validate_mangapill_url(url, short_name)
        entries.append(MangaEntry(short_name=short_name, url=url))
        seen_short_names.add(short_name)

    if not entries:
        raise ValueError("No manga entries found in the YAML config.")

    return entries


def _read_positive_int(name: str, *, default: int) -> int:
    raw_value = os.getenv(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer.") from exc
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero.")
    return value


def _validate_mangapill_url(url: str, short_name: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"'{short_name}' URL must start with http:// or https://.")
    if parsed.netloc not in {"mangapill.com", "www.mangapill.com"}:
        raise ValueError(f"'{short_name}' URL must point to mangapill.com.")
