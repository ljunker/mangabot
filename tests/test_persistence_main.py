from __future__ import annotations

# pylint: disable=consider-using-with

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import mangabot.main as main_module
from mangabot.config import GuildConfig, Settings
from mangabot.database import ConfigStore
from mangabot.state import StateStore


class ConfigStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "mangabot.db"
        self.store = ConfigStore(self.db_path)
        self.addCleanup(self.store.close)

    def test_upsert_add_update_tags_and_recent_announcements(self) -> None:
        guild_config = self.store.upsert_guild_config(1, 101)
        self.assertEqual(guild_config.forum_channel_id, 101)
        self.store.set_admin_channel_id(1, 202)
        self.store.add_manga(1, "one-piece", "https://mangapill.com/manga/2/one-piece")
        self.store.set_manga_forum_tag_ids(1, "one-piece", [9, 7, 9])
        self.store.add_command_role_id(1, "add-manga", 500)
        self.store.add_command_role_id(1, "add-manga", 400)

        loaded = self.store.get_guild_config(1)
        assert loaded is not None
        self.assertEqual(loaded.admin_channel_id, 202)
        self.assertEqual(loaded.mangas[0].forum_tag_ids, [7, 9])
        self.assertEqual(loaded.command_role_ids["add-manga"], [400, 500])

        self.store.record_announcement(
            scope_key=loaded.scope_key,
            guild_id=1,
            short_name="one-piece",
            manga_title="One Piece",
            chapter_title="Chapter 1176",
            chapter_url="https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
            thread_id=303,
            is_test=False,
        )
        self.store.record_announcement(
            scope_key=loaded.scope_key,
            guild_id=1,
            short_name="one-piece",
            manga_title="One Piece",
            chapter_title="Chapter 1177",
            chapter_url="https://mangapill.com/chapters/2-11177000/one-piece-chapter-1177",
            thread_id=None,
            is_test=True,
        )

        self.assertEqual(len(self.store.list_recent_announcements()), 2)
        self.assertEqual(len(self.store.list_recent_announcements(guild_id=1)), 2)
        self.assertEqual(self.store.list_recent_announcements(limit=0), [])

    def test_upsert_clears_manga_tags_when_channel_changes(self) -> None:
        self.store.upsert_guild_config(1, 101)
        self.store.add_manga(1, "one-piece", "https://mangapill.com/manga/2/one-piece")
        self.store.set_manga_forum_tag_ids(1, "one-piece", [9])

        self.store.upsert_guild_config(1, 202)
        loaded = self.store.get_guild_config(1)

        assert loaded is not None
        self.assertEqual(loaded.forum_channel_id, 202)
        self.assertEqual(loaded.mangas[0].forum_tag_ids, [])

    def test_add_manga_requires_existing_guild_and_validates_known_manga(self) -> None:
        with self.assertRaisesRegex(ValueError, "Save the guild settings first"):
            self.store.add_manga(1, "one-piece", "https://mangapill.com/manga/2/one-piece")

        self.store.upsert_guild_config(1, 101)
        self.store.add_manga(1, "one-piece", "https://mangapill.com/manga/2/one-piece")
        self.store.add_manga(1, "one-piece", "https://mangapill.com/manga/2/one-piece")
        self.store.remove_manga(1, "one-piece")

        loaded = self.store.get_guild_config(1)
        assert loaded is not None
        self.assertEqual(loaded.mangas, [])
        with self.assertRaisesRegex(ValueError, "Unknown manga"):
            self.store.set_manga_forum_tag_ids(1, "one-piece", [1])

    def test_set_admin_requires_existing_guild(self) -> None:
        with self.assertRaisesRegex(ValueError, "Save the guild settings first"):
            self.store.set_admin_channel_id(1, 123)

    def test_command_role_updates_require_existing_guild_and_can_be_removed(self) -> None:
        with self.assertRaisesRegex(ValueError, "Save the guild settings first"):
            self.store.add_command_role_id(1, "add-manga", 777)

        self.store.upsert_guild_config(1, 101)
        self.store.add_command_role_id(1, "add-manga", 777)
        self.store.add_command_role_id(1, "add-manga", 888)
        self.store.remove_command_role_id(1, "add-manga", 777)

        loaded = self.store.get_guild_config(1)
        assert loaded is not None
        self.assertEqual(loaded.command_role_ids["add-manga"], [888])

    def test_bootstrap_from_file_imports_once(self) -> None:
        bootstrap_path = Path(self.temp_dir.name) / "mangas.yaml"
        bootstrap_path.write_text(
            """
guilds:
  - guild_id: 5
    forum_channel_id: 50
    admin_channel_id: 60
    mangas:
      - short_name: one-piece
        url: https://mangapill.com/manga/2/one-piece
        forum_tag_ids: [7]
""".strip()
            + "\n",
            encoding="utf-8",
        )

        imported = self.store.bootstrap_from_file(bootstrap_path, None)
        imported_again = self.store.bootstrap_from_file(bootstrap_path, None)

        self.assertEqual(imported, 1)
        self.assertEqual(imported_again, 0)
        loaded = self.store.get_guild_config(5)
        assert loaded is not None
        self.assertEqual(loaded.admin_channel_id, 60)
        self.assertEqual(loaded.mangas[0].forum_tag_ids, [7])

    def test_scope_key_for_guild(self) -> None:
        self.assertEqual(self.store._scope_key_for_guild(123), "guild:123")  # pylint: disable=protected-access


class StateStoreTests(unittest.TestCase):
    def test_load_and_save_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            store = StateStore(path)
            self.assertIsNone(store.get_last_seen("guild:1", "one-piece"))
            store.set_last_seen("guild:1", "one-piece", "chapter-1")
            self.assertEqual(store.get_last_seen("guild:1", "one-piece"), "chapter-1")
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["guild:1"]["one-piece"], "chapter-1")

    def test_load_legacy_flat_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            path.write_text(json.dumps({"one-piece": "chapter-1"}), encoding="utf-8")
            store = StateStore(path, legacy_scope="channel:123")

            self.assertEqual(store.get_last_seen("channel:123", "one-piece"), "chapter-1")

    def test_load_nested_state_and_validate_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state.json"
            path.write_text(json.dumps({"guild:1": {"one-piece": "chapter-1"}}), encoding="utf-8")
            store = StateStore(path)
            self.assertEqual(store.get_last_seen("guild:1", "one-piece"), "chapter-1")

            path.write_text(json.dumps(["bad"]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must contain a JSON object"):
                StateStore(path)

            path.write_text(json.dumps({"guild:1": ["bad"]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must contain a JSON object"):
                StateStore(path)


class MainTests(unittest.TestCase):
    def test_main_runs_client_and_closes_store(self) -> None:
        settings = Settings(
            discord_token="token",
            legacy_forum_channel_id=None,
            manga_config_path=Path("mangas.yaml"),
            database_path=Path("db.sqlite"),
            state_path=Path("state.json"),
            poll_interval_seconds=300,
            request_timeout_seconds=20,
            web=None,
        )
        config_store = Mock()
        config_store.bootstrap_from_file.return_value = 1
        config_store.list_guild_configs.return_value = [GuildConfig("guild:1", 1, 2, None, [])]
        client = Mock()

        with patch("mangabot.main.load_settings", return_value=settings), patch(
            "mangabot.main.ConfigStore", return_value=config_store
        ), patch("mangabot.main.StateStore") as state_store_cls, patch(
            "mangabot.main.MangaBot", return_value=client
        ), patch("mangabot.main.LOGGER.info") as logger_info:
            main_module.main()

        state_store_cls.assert_called_once_with(settings.state_path, legacy_scope=None)
        client.run.assert_called_once_with("token", log_handler=None)
        config_store.close.assert_called_once()
        logger_info.assert_called_once()

    def test_main_closes_store_when_client_run_fails(self) -> None:
        settings = Settings(
            discord_token="token",
            legacy_forum_channel_id=None,
            manga_config_path=Path("mangas.yaml"),
            database_path=Path("db.sqlite"),
            state_path=Path("state.json"),
            poll_interval_seconds=300,
            request_timeout_seconds=20,
            web=None,
        )
        config_store = Mock()
        config_store.bootstrap_from_file.return_value = 0
        config_store.list_guild_configs.return_value = []
        client = Mock()
        client.run.side_effect = RuntimeError("boom")

        with patch("mangabot.main.load_settings", return_value=settings), patch(
            "mangabot.main.ConfigStore", return_value=config_store
        ), patch("mangabot.main.StateStore"), patch("mangabot.main.MangaBot", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                main_module.main()

        config_store.close.assert_called_once()
