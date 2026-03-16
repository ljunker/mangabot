from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import GuildConfig, MangaEntry, load_bootstrap_guild_configs, validate_manga_entry
from .models import AnnouncementRecord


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
            SELECT scope_key, guild_id, forum_channel_id, admin_channel_id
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
        tag_rows = self._connection.execute(
            """
            SELECT scope_key, short_name, tag_id
            FROM manga_forum_tags
            ORDER BY scope_key, short_name, tag_id
            """
        ).fetchall()
        command_permission_rows = self._connection.execute(
            """
            SELECT scope_key, command_name, role_id
            FROM guild_command_permissions
            ORDER BY scope_key, command_name, role_id
            """
        ).fetchall()
        mangas_by_scope: dict[str, list[MangaEntry]] = {}
        tags_by_manga: dict[tuple[str, str], list[int]] = {}
        command_roles_by_scope: dict[str, dict[str, list[int]]] = {}
        for row in tag_rows:
            tags_by_manga.setdefault(
                (str(row["scope_key"]), str(row["short_name"])),
                [],
            ).append(int(row["tag_id"]))
        for row in command_permission_rows:
            scope_key = str(row["scope_key"])
            command_name = str(row["command_name"])
            command_roles_by_scope.setdefault(scope_key, {}).setdefault(command_name, []).append(int(row["role_id"]))
        for row in manga_rows:
            scope_key = str(row["scope_key"])
            short_name = str(row["short_name"])
            mangas_by_scope.setdefault(scope_key, []).append(
                MangaEntry(
                    short_name=short_name,
                    url=str(row["url"]),
                    forum_tag_ids=tags_by_manga.get((scope_key, short_name), []),
                )
            )

        return [
            GuildConfig(
                scope_key=str(row["scope_key"]),
                guild_id=int(row["guild_id"]) if row["guild_id"] is not None else None,
                forum_channel_id=int(row["forum_channel_id"]),
                admin_channel_id=int(row["admin_channel_id"]) if row["admin_channel_id"] is not None else None,
                mangas=mangas_by_scope.get(str(row["scope_key"]), []),
                command_role_ids=command_roles_by_scope.get(str(row["scope_key"]), {}),
            )
            for row in rows
        ]

    def get_guild_config(self, guild_id: int) -> GuildConfig | None:
        scope_key = self._scope_key_for_guild(guild_id)
        rows = [config for config in self.list_guild_configs() if config.scope_key == scope_key]
        return rows[0] if rows else None

    def upsert_guild_config(self, guild_id: int, forum_channel_id: int) -> GuildConfig:
        scope_key = self._scope_key_for_guild(guild_id)
        existing = self._connection.execute(
            "SELECT forum_channel_id FROM guild_configs WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO guild_configs (scope_key, guild_id, forum_channel_id, admin_channel_id)
                VALUES (?, ?, ?, COALESCE((SELECT admin_channel_id FROM guild_configs WHERE scope_key = ?), NULL))
                ON CONFLICT(scope_key) DO UPDATE
                SET guild_id = excluded.guild_id,
                    forum_channel_id = excluded.forum_channel_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (scope_key, guild_id, forum_channel_id, scope_key),
            )
            if existing is not None and int(existing["forum_channel_id"]) != forum_channel_id:
                self._connection.execute(
                    "DELETE FROM manga_forum_tags WHERE scope_key = ?",
                    (scope_key,),
                )

        guild_config = self.get_guild_config(guild_id)
        if guild_config is None:
            raise RuntimeError(f"Failed to load config for guild {guild_id}")
        return guild_config

    def set_admin_channel_id(self, guild_id: int, admin_channel_id: int | None) -> None:
        scope_key = self._scope_key_for_guild(guild_id)
        if self.get_guild_config(guild_id) is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")
        with self._connection:
            self._connection.execute(
                """
                UPDATE guild_configs
                SET admin_channel_id = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE scope_key = ?
                """,
                (admin_channel_id, scope_key),
            )

    def set_manga_forum_tag_ids(self, guild_id: int, short_name: str, forum_tag_ids: list[int]) -> None:
        scope_key = self._scope_key_for_guild(guild_id)
        guild_config = self.get_guild_config(guild_id)
        if guild_config is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")
        if not any(manga.short_name == short_name for manga in guild_config.mangas):
            raise ValueError(f"Unknown manga: {short_name}")

        normalized_tag_ids = sorted(set(forum_tag_ids))
        with self._connection:
            self._connection.execute(
                """
                DELETE FROM manga_forum_tags
                WHERE scope_key = ? AND short_name = ?
                """,
                (scope_key, short_name),
            )
            self._connection.executemany(
                """
                INSERT INTO manga_forum_tags (scope_key, short_name, tag_id)
                VALUES (?, ?, ?)
                """,
                [(scope_key, short_name, tag_id) for tag_id in normalized_tag_ids],
            )

    def set_command_role_ids(self, guild_id: int, command_name: str, role_ids: list[int]) -> None:
        scope_key = self._scope_key_for_guild(guild_id)
        if self.get_guild_config(guild_id) is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")

        normalized_role_ids = sorted(set(role_ids))
        with self._connection:
            self._connection.execute(
                """
                DELETE FROM guild_command_permissions
                WHERE scope_key = ? AND command_name = ?
                """,
                (scope_key, command_name),
            )
            self._connection.executemany(
                """
                INSERT INTO guild_command_permissions (scope_key, command_name, role_id)
                VALUES (?, ?, ?)
                """,
                [(scope_key, command_name, role_id) for role_id in normalized_role_ids],
            )

    def add_command_role_id(self, guild_id: int, command_name: str, role_id: int) -> None:
        guild_config = self.get_guild_config(guild_id)
        if guild_config is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")
        role_ids = guild_config.command_role_ids.get(command_name, [])
        self.set_command_role_ids(guild_id, command_name, [*role_ids, role_id])

    def remove_command_role_id(self, guild_id: int, command_name: str, role_id: int) -> None:
        guild_config = self.get_guild_config(guild_id)
        if guild_config is None:
            raise ValueError("Save the guild settings first so the bot knows which forum channel to use.")
        role_ids = [existing_role_id for existing_role_id in guild_config.command_role_ids.get(command_name, []) if existing_role_id != role_id]
        self.set_command_role_ids(guild_id, command_name, role_ids)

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

    def record_announcement(  # pylint: disable=too-many-arguments
        self,
        *,
        scope_key: str,
        guild_id: int | None,
        short_name: str,
        manga_title: str,
        chapter_title: str,
        chapter_url: str,
        thread_id: int | None,
        is_test: bool,
    ) -> None:
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO announcement_history (
                    scope_key,
                    guild_id,
                    short_name,
                    manga_title,
                    chapter_title,
                    chapter_url,
                    thread_id,
                    is_test
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope_key,
                    guild_id,
                    short_name,
                    manga_title,
                    chapter_title,
                    chapter_url,
                    thread_id,
                    1 if is_test else 0,
                ),
            )

    def list_recent_announcements(
        self,
        *,
        limit: int = 20,
        guild_id: int | None = None,
    ) -> list[AnnouncementRecord]:
        if limit <= 0:
            return []

        parameters: list[object] = []
        where_clause = ""
        if guild_id is not None:
            where_clause = "WHERE guild_id = ?"
            parameters.append(guild_id)
        parameters.append(limit)
        rows = self._connection.execute(
            f"""
            SELECT id, scope_key, guild_id, short_name, manga_title, chapter_title, chapter_url, thread_id, is_test, created_at
            FROM announcement_history
            {where_clause}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            parameters,
        ).fetchall()
        return [
            AnnouncementRecord(
                id=int(row["id"]),
                scope_key=str(row["scope_key"]),
                guild_id=int(row["guild_id"]) if row["guild_id"] is not None else None,
                short_name=str(row["short_name"]),
                manga_title=str(row["manga_title"]),
                chapter_title=str(row["chapter_title"]),
                chapter_url=str(row["chapter_url"]),
                thread_id=int(row["thread_id"]) if row["thread_id"] is not None else None,
                is_test=bool(row["is_test"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def _initialize(self) -> None:
        with self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS guild_configs (
                    scope_key TEXT PRIMARY KEY,
                    guild_id INTEGER,
                    forum_channel_id INTEGER NOT NULL,
                    admin_channel_id INTEGER,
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

                CREATE TABLE IF NOT EXISTS guild_forum_tags (
                    scope_key TEXT NOT NULL,
                    tag_id INTEGER NOT NULL,
                    PRIMARY KEY (scope_key, tag_id),
                    FOREIGN KEY (scope_key)
                        REFERENCES guild_configs(scope_key)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS manga_forum_tags (
                    scope_key TEXT NOT NULL,
                    short_name TEXT NOT NULL,
                    tag_id INTEGER NOT NULL,
                    PRIMARY KEY (scope_key, short_name, tag_id),
                    FOREIGN KEY (scope_key, short_name)
                        REFERENCES manga_entries(scope_key, short_name)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS announcement_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    guild_id INTEGER,
                    short_name TEXT NOT NULL,
                    manga_title TEXT NOT NULL,
                    chapter_title TEXT NOT NULL,
                    chapter_url TEXT NOT NULL,
                    thread_id INTEGER,
                    is_test INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_announcement_history_created_at
                    ON announcement_history(created_at DESC, id DESC);

                CREATE INDEX IF NOT EXISTS idx_announcement_history_guild_id
                    ON announcement_history(guild_id, created_at DESC, id DESC);

                CREATE TABLE IF NOT EXISTS guild_command_permissions (
                    scope_key TEXT NOT NULL,
                    command_name TEXT NOT NULL,
                    role_id INTEGER NOT NULL,
                    PRIMARY KEY (scope_key, command_name, role_id),
                    FOREIGN KEY (scope_key)
                        REFERENCES guild_configs(scope_key)
                        ON DELETE CASCADE
                );
                """
            )
            columns = {
                str(row["name"])
                for row in self._connection.execute("PRAGMA table_info(guild_configs)").fetchall()
            }
            if "admin_channel_id" not in columns:
                self._connection.execute(
                    "ALTER TABLE guild_configs ADD COLUMN admin_channel_id INTEGER"
                )
            self._connection.execute(
                """
                INSERT INTO manga_forum_tags (scope_key, short_name, tag_id)
                SELECT m.scope_key, m.short_name, g.tag_id
                FROM manga_entries AS m
                JOIN guild_forum_tags AS g
                  ON g.scope_key = m.scope_key
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM manga_forum_tags AS t
                    WHERE t.scope_key = m.scope_key
                      AND t.short_name = m.short_name
                      AND t.tag_id = g.tag_id
                )
                """
            )
            self._connection.execute("DELETE FROM guild_forum_tags")

    def _upsert_scope(self, guild_config: GuildConfig) -> None:
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO guild_configs (scope_key, guild_id, forum_channel_id, admin_channel_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE
                SET guild_id = excluded.guild_id,
                    forum_channel_id = excluded.forum_channel_id,
                    admin_channel_id = excluded.admin_channel_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    guild_config.scope_key,
                    guild_config.guild_id,
                    guild_config.forum_channel_id,
                    guild_config.admin_channel_id,
                ),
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
                for tag_id in sorted(set(manga.forum_tag_ids)):
                    self._connection.execute(
                        """
                        INSERT INTO manga_forum_tags (scope_key, short_name, tag_id)
                        VALUES (?, ?, ?)
                        ON CONFLICT(scope_key, short_name, tag_id) DO NOTHING
                        """,
                        (guild_config.scope_key, manga.short_name, tag_id),
                    )

    def _scope_key_for_guild(self, guild_id: int) -> str:
        return f"guild:{guild_id}"
