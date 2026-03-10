from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import GuildConfig, MangaEntry, load_bootstrap_guild_configs, validate_manga_entry


class ConfigStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self._path)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._initialize()

    def close(self) -> None:
        self._connection.close()

    def bootstrap_from_file(self, config_path: Path, legacy_forum_channel_id: int | None) -> int:
        if self.count_guild_configs() > 0:
            return 0

        guild_configs = load_bootstrap_guild_configs(config_path, legacy_forum_channel_id)
        for guild_config in guild_configs:
            self._upsert_scope(guild_config)

        return len(guild_configs)

    def count_guild_configs(self) -> int:
        row = self._connection.execute("SELECT COUNT(*) AS count FROM guild_configs").fetchone()
        return int(row["count"])

    def list_guild_configs(self) -> list[GuildConfig]:
        rows = self._connection.execute(
            """
            SELECT scope_key, guild_id, forum_channel_id
            FROM guild_configs
            ORDER BY COALESCE(guild_id, forum_channel_id), scope_key
            """
        ).fetchall()

        manga_rows = self._connection.execute(
            """
            SELECT scope_key, short_name, url
            FROM manga_entries
            ORDER BY scope_key, short_name
            """
        ).fetchall()
        mangas_by_scope: dict[str, list[MangaEntry]] = {}
        for row in manga_rows:
            mangas_by_scope.setdefault(str(row["scope_key"]), []).append(
                MangaEntry(short_name=str(row["short_name"]), url=str(row["url"]))
            )

        return [
            GuildConfig(
                scope_key=str(row["scope_key"]),
                guild_id=int(row["guild_id"]) if row["guild_id"] is not None else None,
                forum_channel_id=int(row["forum_channel_id"]),
                mangas=mangas_by_scope.get(str(row["scope_key"]), []),
            )
            for row in rows
        ]

    def get_guild_config(self, guild_id: int) -> GuildConfig | None:
        scope_key = self._scope_key_for_guild(guild_id)
        rows = [config for config in self.list_guild_configs() if config.scope_key == scope_key]
        return rows[0] if rows else None

    def upsert_guild_config(self, guild_id: int, forum_channel_id: int) -> GuildConfig:
        scope_key = self._scope_key_for_guild(guild_id)
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO guild_configs (scope_key, guild_id, forum_channel_id)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE
                SET guild_id = excluded.guild_id,
                    forum_channel_id = excluded.forum_channel_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (scope_key, guild_id, forum_channel_id),
            )

        guild_config = self.get_guild_config(guild_id)
        if guild_config is None:
            raise RuntimeError(f"Failed to load config for guild {guild_id}")
        return guild_config

    def add_manga(self, guild_id: int, short_name: str, url: str) -> None:
        manga = validate_manga_entry(short_name, url)
        scope_key = self._scope_key_for_guild(guild_id)
        if self.get_guild_config(guild_id) is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO manga_entries (scope_key, short_name, url)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key, short_name) DO UPDATE
                SET url = excluded.url
                """,
                (scope_key, manga.short_name, manga.url),
            )

    def remove_manga(self, guild_id: int, short_name: str) -> None:
        scope_key = self._scope_key_for_guild(guild_id)
        with self._connection:
            self._connection.execute(
                "DELETE FROM manga_entries WHERE scope_key = ? AND short_name = ?",
                (scope_key, short_name),
            )

    def _initialize(self) -> None:
        with self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS guild_configs (
                    scope_key TEXT PRIMARY KEY,
                    guild_id INTEGER,
                    forum_channel_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_guild_configs_guild_id
                    ON guild_configs(guild_id)
                    WHERE guild_id IS NOT NULL;

                CREATE UNIQUE INDEX IF NOT EXISTS idx_guild_configs_forum_channel_id
                    ON guild_configs(forum_channel_id);

                CREATE TABLE IF NOT EXISTS manga_entries (
                    scope_key TEXT NOT NULL,
                    short_name TEXT NOT NULL,
                    url TEXT NOT NULL,
                    PRIMARY KEY (scope_key, short_name),
                    FOREIGN KEY (scope_key)
                        REFERENCES guild_configs(scope_key)
                        ON DELETE CASCADE
                );
                """
            )

    def _upsert_scope(self, guild_config: GuildConfig) -> None:
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO guild_configs (scope_key, guild_id, forum_channel_id)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE
                SET guild_id = excluded.guild_id,
                    forum_channel_id = excluded.forum_channel_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (guild_config.scope_key, guild_config.guild_id, guild_config.forum_channel_id),
            )
            for manga in guild_config.mangas:
                self._connection.execute(
                    """
                    INSERT INTO manga_entries (scope_key, short_name, url)
                    VALUES (?, ?, ?)
                    ON CONFLICT(scope_key, short_name) DO UPDATE
                    SET url = excluded.url
                    """,
                    (guild_config.scope_key, manga.short_name, manga.url),
                )

    def _scope_key_for_guild(self, guild_id: int) -> str:
        return f"guild:{guild_id}"
