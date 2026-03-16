from __future__ import annotations

# pylint: disable=protected-access,too-few-public-methods,too-many-instance-attributes,duplicate-code

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from discord import app_commands

from mangabot.bot_commands import register_app_commands
from mangabot.config import GuildConfig, MangaEntry


class FakeTree:
    def __init__(self) -> None:
        self.added_commands = []
        self.error_handler = None

    def add_command(self, command) -> None:
        self.added_commands.append(command)

    def error(self, func):
        self.error_handler = func
        return func


class FakeBot:
    def __init__(self) -> None:
        self.tree = FakeTree()
        self.config_store = Mock()
        self.validate_forum_channel_assignment = AsyncMock()
        self.validate_admin_channel_assignment = AsyncMock()
        self.get_forum_channel = AsyncMock()
        self.format_forum_tag_names = Mock(return_value="`News`")
        self.ensure_manage_guild = AsyncMock()
        self.ensure_command_access = AsyncMock()
        self.send_interaction_message = AsyncMock()
        self.match_forum_tags_by_name = Mock(return_value=[SimpleNamespace(id=1, name="News")])
        self.get_manga_entry = Mock(
            return_value=MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [2])
        )
        self.autocomplete_forum_tags = AsyncMock(return_value=[app_commands.Choice(name="News", value="News")])
        self.send_test_announcement = AsyncMock()


class FakeResponse:
    def __init__(self) -> None:
        self._done = False
        self.defer = AsyncMock()
        self.send_message = AsyncMock()

    def is_done(self) -> bool:
        return self._done


class BotCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = FakeBot()
        register_app_commands(self.bot)
        self.group = self.bot.tree.added_commands[0]
        self.commands = {command.name: command for command in self.group.commands}
        self.autocomplete_map = {
            command.name: {
                name: parameter.autocomplete
                for name, parameter in command._params.items()  # type: ignore[attr-defined]
                if getattr(parameter, "autocomplete", None) is not None
            }
            for command in self.group.commands
        }
        self.guild = SimpleNamespace(id=7)
        self.response = FakeResponse()
        self.followup = SimpleNamespace(send=AsyncMock())
        self.interaction = SimpleNamespace(
            guild=self.guild,
            response=self.response,
            followup=self.followup,
            namespace=SimpleNamespace(short_name="one-piece"),
        )
        self.bot.config_store.get_guild_config.return_value = GuildConfig(
            "guild:7",
            7,
            100,
            200,
            [MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [1])],
            {"add-manga": [555]},
        )
        self.bot.get_forum_channel.return_value = SimpleNamespace(flags=SimpleNamespace(require_tag=False))

    async def test_list_command_reports_current_config(self) -> None:
        await self.commands["list"].callback(self.interaction)
        self.bot.send_interaction_message.assert_awaited_once()
        sent_message = self.bot.send_interaction_message.await_args.args[1]
        self.assertIn("Forum channel", sent_message)
        self.assertIn("one-piece", sent_message)
        self.assertIn("add-manga", sent_message)

    async def test_set_channel_add_remove_and_set_admin(self) -> None:
        await self.commands["set-channel"].callback(self.interaction, SimpleNamespace(id=123, mention="#forum"))
        self.bot.config_store.upsert_guild_config.assert_called_once_with(7, 123)
        self.bot.ensure_command_access.assert_awaited_with(self.interaction, "set-channel")

        await self.commands["add"].callback(self.interaction, "kagurabachi", "https://mangapill.com/manga/4596/kagurabachi")
        self.bot.config_store.add_manga.assert_called_once_with(7, "kagurabachi", "https://mangapill.com/manga/4596/kagurabachi")
        self.bot.ensure_command_access.assert_any_await(self.interaction, "add-manga")

        await self.commands["remove"].callback(self.interaction, "one-piece")
        self.bot.config_store.remove_manga.assert_called_once_with(7, "one-piece")
        self.bot.ensure_command_access.assert_any_await(self.interaction, "remove-manga")

        await self.commands["set-admin"].callback(self.interaction, SimpleNamespace(id=999, mention="#admin"))
        self.bot.config_store.set_admin_channel_id.assert_called_once_with(7, 999)
        self.bot.ensure_command_access.assert_any_await(self.interaction, "set-admin")

    async def test_add_tag_remove_tag_and_test_command(self) -> None:
        forum_channel = SimpleNamespace(flags=SimpleNamespace(require_tag=False))
        self.bot.get_forum_channel.return_value = forum_channel

        await self.commands["add-tag"].callback(self.interaction, "one-piece", "News")
        self.bot.config_store.set_manga_forum_tag_ids.assert_called_with(7, "one-piece", [1, 2])

        self.bot.config_store.set_manga_forum_tag_ids.reset_mock()
        await self.commands["remove-tag"].callback(self.interaction, "one-piece", "News")
        self.bot.config_store.set_manga_forum_tag_ids.assert_called_with(7, "one-piece", [2])

        await self.commands["test"].callback(self.interaction)
        self.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.bot.send_test_announcement.assert_awaited_once_with(7)
        self.followup.send.assert_awaited_with("Test post sent.", ephemeral=True)
        self.bot.ensure_command_access.assert_any_await(self.interaction, "add-tag")
        self.bot.ensure_command_access.assert_any_await(self.interaction, "remove-tag")
        self.bot.ensure_command_access.assert_any_await(self.interaction, "test")

    async def test_add_right_remove_right_commands(self) -> None:
        role = SimpleNamespace(id=555, mention="@mangaman")

        await self.commands["add-right"].callback(self.interaction, "add-manga", role)
        self.bot.ensure_manage_guild.assert_awaited()
        self.bot.config_store.add_command_role_id.assert_called_once_with(7, "add-manga", 555)

        await self.commands["remove-right"].callback(self.interaction, "add", role)
        self.bot.config_store.remove_command_role_id.assert_called_once_with(7, "add-manga", 555)

    async def test_command_errors_are_reported(self) -> None:
        self.bot.config_store.add_manga.side_effect = ValueError("bad manga")
        await self.commands["add"].callback(self.interaction, "bad", "https://mangapill.com/manga/1/bad")
        self.bot.send_interaction_message.assert_awaited_with(self.interaction, "bad manga")

        self.bot.send_test_announcement.side_effect = RuntimeError("boom")
        await self.commands["test"].callback(self.interaction)
        self.followup.send.assert_awaited_with("boom", ephemeral=True)

    async def test_missing_configuration_paths_are_reported(self) -> None:
        self.bot.config_store.get_guild_config.return_value = None

        await self.commands["list"].callback(self.interaction)
        self.bot.send_interaction_message.assert_awaited_with(
            self.interaction,
            "No configuration yet. Set a forum channel first with `/manga set-channel`.",
        )

        self.bot.send_interaction_message.reset_mock()
        await self.commands["set-admin"].callback(self.interaction, SimpleNamespace(id=1, mention="#admin"))
        self.bot.send_interaction_message.assert_awaited_with(
            self.interaction,
            "Save the forum channel first with `/manga set-channel`.",
        )

        self.bot.send_interaction_message.reset_mock()
        await self.commands["add-tag"].callback(self.interaction, "one-piece", "News")
        self.bot.send_interaction_message.assert_awaited_with(
            self.interaction,
            "Save the forum channel first with `/manga set-channel`.",
        )

    async def test_autocomplete_paths(self) -> None:
        remove_short = self.autocomplete_map["remove"]["short_name"]
        choices = await remove_short(self.interaction, "one")
        self.assertEqual([choice.value for choice in choices], ["one-piece"])

        add_tag_short = self.autocomplete_map["add-tag"]["short_name"]
        tag_choices = await add_tag_short(self.interaction, "one")
        self.assertEqual([choice.value for choice in tag_choices], ["one-piece"])

        add_tag_tag = self.autocomplete_map["add-tag"]["tag"]
        available_tag_choices = await add_tag_tag(self.interaction, "n")
        self.assertEqual([choice.value for choice in available_tag_choices], ["News"])

        remove_tag_tag = self.autocomplete_map["remove-tag"]["tag"]
        self.bot.get_forum_channel.return_value = SimpleNamespace(
            available_tags=[SimpleNamespace(id=1, name="News"), SimpleNamespace(id=2, name="Spoilers")],
            flags=SimpleNamespace(require_tag=False),
        )
        self.bot.get_manga_entry.return_value = MangaEntry(
            "one-piece",
            "https://mangapill.com/manga/2/one-piece",
            [1],
        )
        configured_tag_choices = await remove_tag_tag(self.interaction, "n")
        self.assertEqual([choice.value for choice in configured_tag_choices], ["News"])

        command_choices = await self.autocomplete_map["add-right"]["command"](self.interaction, "add")
        self.assertIn("add-manga", [choice.value for choice in command_choices])

    async def test_global_error_handler(self) -> None:
        await self.bot.tree.error_handler(self.interaction, app_commands.CheckFailure("nope"))
        self.bot.send_interaction_message.assert_awaited_with(self.interaction, "nope")

        self.bot.send_interaction_message.reset_mock()
        await self.bot.tree.error_handler(self.interaction, app_commands.AppCommandError("boom"))
        self.bot.send_interaction_message.assert_awaited_with(
            self.interaction,
            "The command failed. Check the bot logs for details.",
        )

    async def test_commands_require_guild_context(self) -> None:
        self.interaction.guild = None
        await self.commands["list"].callback(self.interaction)
        self.bot.send_interaction_message.assert_awaited_with(
            self.interaction,
            "This command can only be used in a server.",
        )

        self.bot.send_interaction_message.reset_mock()
        await self.commands["set-channel"].callback(self.interaction, SimpleNamespace(id=1, mention="#forum"))
        await self.commands["add"].callback(self.interaction, "one-piece", "https://mangapill.com/manga/2/one-piece")
        await self.commands["set-admin"].callback(self.interaction, SimpleNamespace(id=1, mention="#admin"))
        await self.commands["remove"].callback(self.interaction, "one-piece")
        await self.commands["add-tag"].callback(self.interaction, "one-piece", "News")
        await self.commands["remove-tag"].callback(self.interaction, "one-piece", "News")
        await self.commands["test"].callback(self.interaction)
        await self.commands["add-right"].callback(self.interaction, "add-manga", SimpleNamespace(id=1, mention="@role"))
        await self.commands["remove-right"].callback(self.interaction, "add-manga", SimpleNamespace(id=1, mention="@role"))
        self.assertEqual(self.bot.send_interaction_message.await_count, 9)

    async def test_command_edge_cases(self) -> None:
        self.bot.config_store.get_guild_config.return_value = GuildConfig("guild:7", 7, 100, 200, [])
        await self.commands["list"].callback(self.interaction)
        self.assertIn("No mangas configured yet.", self.bot.send_interaction_message.await_args.args[1])

        self.bot.send_interaction_message.reset_mock()
        self.bot.get_forum_channel.return_value = SimpleNamespace(flags=SimpleNamespace(require_tag=True))
        self.bot.get_manga_entry.return_value = MangaEntry(
            "one-piece",
            "https://mangapill.com/manga/2/one-piece",
            [1],
        )
        self.bot.match_forum_tags_by_name.return_value = [SimpleNamespace(id=1, name="News")]
        await self.commands["remove-tag"].callback(self.interaction, "one-piece", "News")
        self.bot.send_interaction_message.assert_awaited_with(
            self.interaction,
            "This forum channel requires at least one tag for `one-piece`.",
        )

    async def test_autocomplete_empty_paths(self) -> None:
        self.interaction.guild = None
        remove_short = self.autocomplete_map["remove"]["short_name"]
        self.assertEqual(await remove_short(self.interaction, "one"), [])

        self.interaction.guild = self.guild
        self.bot.config_store.get_guild_config.return_value = None
        self.assertEqual(await remove_short(self.interaction, "one"), [])

        remove_tag_tag = self.autocomplete_map["remove-tag"]["tag"]
        self.assertEqual(await remove_tag_tag(self.interaction, "n"), [])

        self.bot.config_store.get_guild_config.return_value = GuildConfig("guild:7", 7, 100, 200, [])
        self.interaction.namespace = SimpleNamespace(short_name="")
        self.assertEqual(await remove_tag_tag(self.interaction, "n"), [])

        self.interaction.namespace = SimpleNamespace(short_name="one-piece")
        self.bot.get_forum_channel.side_effect = ValueError("bad")
        self.assertEqual(await remove_tag_tag(self.interaction, "n"), [])
