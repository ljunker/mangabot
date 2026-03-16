from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mangabot.config import (
    load_bootstrap_guild_configs,
    load_settings,
    validate_manga_entry,
)


class ConfigTests(unittest.TestCase):
    def test_load_settings_without_web(self) -> None:
        with patch.dict(
            os.environ,
            {
                "DISCORD_BOT_TOKEN": "token",
                "MANGA_CONFIG_PATH": "~/mangas.yaml",
                "DATABASE_PATH": "~/db.sqlite",
                "STATE_PATH": "~/state.json",
                "POLL_INTERVAL_SECONDS": "123",
                "REQUEST_TIMEOUT_SECONDS": "9",
            },
            clear=True,
        ):
            settings = load_settings()

        self.assertEqual(settings.discord_token, "token")
        self.assertIsNone(settings.legacy_forum_channel_id)
        self.assertEqual(settings.manga_config_path, Path("~/mangas.yaml").expanduser())
        self.assertEqual(settings.database_path, Path("~/db.sqlite").expanduser())
        self.assertEqual(settings.state_path, Path("~/state.json").expanduser())
        self.assertEqual(settings.poll_interval_seconds, 123)
        self.assertEqual(settings.request_timeout_seconds, 9)
        self.assertIsNone(settings.web)

    def test_load_settings_with_web_and_legacy_channel(self) -> None:
        with patch.dict(
            os.environ,
            {
                "DISCORD_BOT_TOKEN": "token",
                "DISCORD_FORUM_CHANNEL_ID": "42",
                "WEB_HOST": "127.0.0.1",
                "WEB_PORT": "9999",
                "WEB_SESSION_SECRET": "secret",
                "DISCORD_CLIENT_ID": "client",
                "DISCORD_CLIENT_SECRET": "client-secret",
                "DISCORD_OAUTH_REDIRECT_URI": "http://localhost/callback",
            },
            clear=True,
        ):
            settings = load_settings()

        self.assertEqual(settings.legacy_forum_channel_id, 42)
        self.assertIsNotNone(settings.web)
        assert settings.web is not None
        self.assertEqual(settings.web.host, "127.0.0.1")
        self.assertEqual(settings.web.port, 9999)
        self.assertEqual(settings.web.session_secret, "secret")

    def test_load_settings_validates_required_values(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "DISCORD_BOT_TOKEN is required"):
                load_settings()

        with patch.dict(
            os.environ,
            {"DISCORD_BOT_TOKEN": "token", "DISCORD_FORUM_CHANNEL_ID": "nope"},
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "DISCORD_FORUM_CHANNEL_ID must be an integer"):
                load_settings()

        with patch.dict(
            os.environ,
            {
                "DISCORD_BOT_TOKEN": "token",
                "WEB_SESSION_SECRET": "secret",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "must all be set to enable the web interface"):
                load_settings()

    def test_load_bootstrap_guild_configs_for_legacy_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "mangas.yaml"
            config_path.write_text(
                """
mangas:
  - short_name: one-piece
    url: https://mangapill.com/manga/2/one-piece
""".strip()
                + "\n",
                encoding="utf-8",
            )

            configs = load_bootstrap_guild_configs(config_path, 123)

        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].scope_key, "channel:123")
        self.assertEqual(configs[0].mangas[0].short_name, "one-piece")

    def test_load_bootstrap_guild_configs_for_multi_guild_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "mangas.yaml"
            config_path.write_text(
                """
guilds:
  - guild_id: 1
    forum_channel_id: 10
    admin_channel_id: 20
    forum_tag_ids: [111]
    mangas:
      - short_name: one-piece
        url: https://mangapill.com/manga/2/one-piece
  - guild_id: 2
    forum_channel_id: 11
    mangas:
      - short_name: kagurabachi
        url: https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177
        forum_tag_ids: [222, 333]
""".strip()
                + "\n",
                encoding="utf-8",
            )

            configs = load_bootstrap_guild_configs(config_path, None)

        self.assertEqual([config.guild_id for config in configs], [1, 2])
        self.assertEqual(configs[0].admin_channel_id, 20)
        self.assertEqual(configs[0].mangas[0].forum_tag_ids, [111])
        self.assertEqual(configs[1].mangas[0].forum_tag_ids, [222, 333])

    def test_load_bootstrap_guild_configs_handles_missing_file(self) -> None:
        configs = load_bootstrap_guild_configs(Path("/tmp/definitely-missing-mangabot.yaml"), None)
        self.assertEqual(configs, [])

    def test_legacy_config_requires_forum_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "mangas.yaml"
            config_path.write_text(
                """
mangas:
  - short_name: one-piece
    url: https://mangapill.com/manga/2/one-piece
""".strip()
                + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "DISCORD_FORUM_CHANNEL_ID is required"):
                load_bootstrap_guild_configs(config_path, None)

    def test_load_bootstrap_guild_configs_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "mangas.yaml"

            config_path.write_text("guilds: bad\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "'guilds' must be a list"):
                load_bootstrap_guild_configs(config_path, None)

            config_path.write_text("guilds: []\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "No guild entries found"):
                load_bootstrap_guild_configs(config_path, None)

            config_path.write_text(
                """
guilds:
  - guild_id: 1
    forum_channel_id: 2
    mangas:
      - short_name: a
        url: https://mangapill.com/manga/1/a
  - guild_id: 1
    forum_channel_id: 3
    mangas:
      - short_name: b
        url: https://mangapill.com/manga/2/b
""".strip()
                + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "Duplicate guild_id"):
                load_bootstrap_guild_configs(config_path, None)

            config_path.write_text(
                """
mangas: bad
""".strip()
                + "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "must be a list"):
                load_bootstrap_guild_configs(config_path, 123)

    def test_validate_manga_entry_and_url_validation(self) -> None:
        entry = validate_manga_entry(" one-piece ", " https://www.mangapill.com/manga/2/one-piece ")
        self.assertEqual(entry.short_name, "one-piece")
        self.assertEqual(entry.url, "https://www.mangapill.com/manga/2/one-piece")
        self.assertEqual(entry.forum_tag_ids, [])

        webtoon_entry = validate_manga_entry(
            " dungeon-crawler-carl ",
            " https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177 ",
        )
        self.assertEqual(webtoon_entry.short_name, "dungeon-crawler-carl")
        self.assertEqual(
            webtoon_entry.url,
            "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177",
        )

        with self.assertRaisesRegex(ValueError, "short_name is required"):
            validate_manga_entry(" ", "https://mangapill.com/manga/2/one-piece")
        with self.assertRaisesRegex(ValueError, "url is required"):
            validate_manga_entry("one-piece", " ")
        with self.assertRaisesRegex(ValueError, "must start with http:// or https://"):
            validate_manga_entry("one-piece", "ftp://mangapill.com/manga/2/one-piece")
        with self.assertRaisesRegex(ValueError, "must point to mangapill.com or webtoons.com"):
            validate_manga_entry("one-piece", "https://example.com/manga/2/one-piece")
        with self.assertRaisesRegex(ValueError, "must include title_no"):
            validate_manga_entry("dungeon-crawler-carl", "https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list")
