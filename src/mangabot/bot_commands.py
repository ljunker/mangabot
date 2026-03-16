from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands

from .command_rights import autocomplete_managed_command_names, normalize_managed_command_name

LOGGER = logging.getLogger("mangabot")
COMMAND_ERRORS = (ValueError, TypeError, PermissionError, RuntimeError, discord.HTTPException)

if TYPE_CHECKING:
    from .bot import MangaBot


def register_app_commands(bot: MangaBot) -> None:  # pylint: disable=too-many-statements,too-many-locals
    manga_group = app_commands.Group(
        name="manga",
        description="Manage manga bot configuration for this server.",
    )

    @manga_group.command(name="list", description="Show the current manga configuration for this server.")
    async def list_config(interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        guild_config = bot.config_store.get_guild_config(interaction.guild.id)
        if guild_config is None:
            await bot.send_interaction_message(
                interaction,
                "No configuration yet. Set a forum channel first with `/manga set-channel`.",
            )
            return

        forum_channel = await bot.get_forum_channel(guild_config)
        manga_lines = (
            "\n".join(
                f"- `{manga.short_name}` -> {manga.url}"
                f" | tags: {bot.format_forum_tag_names(forum_channel, manga.forum_tag_ids)}"
                for manga in guild_config.mangas
            )
            if guild_config.mangas
            else "No mangas configured yet."
        )
        message = (
            f"Forum channel: <#{guild_config.forum_channel_id}>\n"
            f"Admin channel: {f'<#{guild_config.admin_channel_id}>' if guild_config.admin_channel_id is not None else 'None'}\n"
            f"Command roles:\n{_format_command_roles(guild_config)}\n"
            f"Mangas:\n{manga_lines}"
        )
        await bot.send_interaction_message(interaction, message)

    @manga_group.command(name="set-channel", description="Set the forum channel used for announcements.")
    @app_commands.describe(channel="The Discord forum channel where new chapter posts should be created.")
    async def set_channel(
        interaction: discord.Interaction,
        channel: discord.ForumChannel,
    ) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_command_access(interaction, "set-channel")
        try:
            existing_config = bot.config_store.get_guild_config(interaction.guild.id)
            await bot.validate_forum_channel_assignment(interaction.guild.id, channel.id)
            bot.config_store.upsert_guild_config(interaction.guild.id, channel.id)
        except COMMAND_ERRORS as exc:
            await bot.send_interaction_message(interaction, str(exc))
            return

        message = f"Forum channel set to {channel.mention}."
        if (
            existing_config is not None
            and existing_config.forum_channel_id != channel.id
            and any(manga.forum_tag_ids for manga in existing_config.mangas)
        ):
            message += " Existing manga tags were cleared because they belong to the previous channel."
        await bot.send_interaction_message(interaction, message)

    @manga_group.command(name="add", description="Add or update a manga feed for this server.")
    @app_commands.describe(
        short_name="Short identifier, for example one-piece.",
        url="Supported series URL from Mangapill or WEBTOON.",
    )
    async def add_manga(interaction: discord.Interaction, short_name: str, url: str) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_command_access(interaction, "add-manga")
        try:
            bot.config_store.add_manga(interaction.guild.id, short_name, url)
        except COMMAND_ERRORS as exc:
            await bot.send_interaction_message(interaction, str(exc))
            return

        await bot.send_interaction_message(
            interaction,
            f"Saved manga `{short_name}` for this server.",
        )

    @manga_group.command(name="set-admin", description="Set the text channel for admin error notifications.")
    @app_commands.describe(channel="Text channel where Mangabot should send operational errors.")
    async def set_admin(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_command_access(interaction, "set-admin")
        guild_config = bot.config_store.get_guild_config(interaction.guild.id)
        if guild_config is None:
            await bot.send_interaction_message(
                interaction,
                "Save the forum channel first with `/manga set-channel`.",
            )
            return

        try:
            await bot.validate_admin_channel_assignment(interaction.guild.id, channel.id)
            bot.config_store.set_admin_channel_id(interaction.guild.id, channel.id)
        except COMMAND_ERRORS as exc:
            await bot.send_interaction_message(interaction, str(exc))
            return

        await bot.send_interaction_message(
            interaction,
            f"Admin error channel set to {channel.mention}.",
        )

    @manga_group.command(name="remove", description="Remove a manga feed from this server.")
    @app_commands.describe(short_name="Short identifier of the manga to remove.")
    async def remove_manga(interaction: discord.Interaction, short_name: str) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_command_access(interaction, "remove-manga")
        bot.config_store.remove_manga(interaction.guild.id, short_name)
        await bot.send_interaction_message(
            interaction,
            f"Removed manga `{short_name}` from this server.",
        )

    @manga_group.command(name="add-tag", description="Add a forum tag to one configured manga.")
    @app_commands.describe(short_name="Configured manga short name.", tag="Forum tag name.")
    async def add_tag(interaction: discord.Interaction, short_name: str, tag: str) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_command_access(interaction, "add-tag")
        guild_config = bot.config_store.get_guild_config(interaction.guild.id)
        if guild_config is None:
            await bot.send_interaction_message(
                interaction,
                "Save the forum channel first with `/manga set-channel`.",
            )
            return

        try:
            forum_channel = await bot.get_forum_channel(guild_config)
            manga = bot.get_manga_entry(guild_config, short_name)
            selected_tag = bot.match_forum_tags_by_name(forum_channel, [tag])[0]
            next_tag_ids = sorted(set([*manga.forum_tag_ids, selected_tag.id]))
            bot.config_store.set_manga_forum_tag_ids(interaction.guild.id, manga.short_name, next_tag_ids)
        except COMMAND_ERRORS as exc:
            await bot.send_interaction_message(interaction, str(exc))
            return

        await bot.send_interaction_message(
            interaction,
            f"Added tag `{selected_tag.name}` to manga `{manga.short_name}`.",
        )

    @manga_group.command(name="remove-tag", description="Remove a forum tag from one configured manga.")
    @app_commands.describe(short_name="Configured manga short name.", tag="Forum tag name.")
    async def remove_tag(interaction: discord.Interaction, short_name: str, tag: str) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_command_access(interaction, "remove-tag")
        guild_config = bot.config_store.get_guild_config(interaction.guild.id)
        if guild_config is None:
            await bot.send_interaction_message(
                interaction,
                "Save the forum channel first with `/manga set-channel`.",
            )
            return

        try:
            forum_channel = await bot.get_forum_channel(guild_config)
            manga = bot.get_manga_entry(guild_config, short_name)
            selected_tag = bot.match_forum_tags_by_name(forum_channel, [tag])[0]
            next_tag_ids = [tag_id for tag_id in manga.forum_tag_ids if tag_id != selected_tag.id]
            if forum_channel.flags.require_tag and not next_tag_ids:
                raise ValueError(
                    f"This forum channel requires at least one tag for `{manga.short_name}`."
                )
            bot.config_store.set_manga_forum_tag_ids(interaction.guild.id, manga.short_name, next_tag_ids)
        except COMMAND_ERRORS as exc:
            await bot.send_interaction_message(interaction, str(exc))
            return

        await bot.send_interaction_message(
            interaction,
            f"Removed tag `{selected_tag.name}` from manga `{manga.short_name}`.",
        )

    @manga_group.command(name="add-right", description="Allow one server role to use one manga command.")
    @app_commands.describe(command="Managed manga command name.", role="Discord role allowed to use that command.")
    async def add_right(
        interaction: discord.Interaction,
        command: str,
        role: discord.Role,
    ) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_manage_guild(interaction)
        try:
            command_name = normalize_managed_command_name(command)
            bot.config_store.add_command_role_id(interaction.guild.id, command_name, role.id)
        except COMMAND_ERRORS as exc:
            await bot.send_interaction_message(interaction, str(exc))
            return

        await bot.send_interaction_message(
            interaction,
            f"Role {role.mention} can now use `/manga {command_name}`.",
        )

    @manga_group.command(name="remove-right", description="Remove one server role from one manga command.")
    @app_commands.describe(command="Managed manga command name.", role="Discord role to remove from that command.")
    async def remove_right(
        interaction: discord.Interaction,
        command: str,
        role: discord.Role,
    ) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_manage_guild(interaction)
        try:
            command_name = normalize_managed_command_name(command)
            bot.config_store.remove_command_role_id(interaction.guild.id, command_name, role.id)
        except COMMAND_ERRORS as exc:
            await bot.send_interaction_message(interaction, str(exc))
            return

        await bot.send_interaction_message(
            interaction,
            f"Role {role.mention} can no longer use `/manga {command_name}`.",
        )

    @remove_manga.autocomplete("short_name")
    async def autocomplete_manga_short_name(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []

        guild_config = bot.config_store.get_guild_config(interaction.guild.id)
        if guild_config is None:
            return []

        current_lower = current.lower()
        return [
            app_commands.Choice(name=manga.short_name, value=manga.short_name)
            for manga in guild_config.mangas
            if current_lower in manga.short_name.lower()
        ][:25]

    @add_tag.autocomplete("short_name")
    @remove_tag.autocomplete("short_name")
    async def autocomplete_tag_manga_short_name(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await autocomplete_manga_short_name(interaction, current)

    @add_tag.autocomplete("tag")
    async def autocomplete_available_forum_tags(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await bot.autocomplete_forum_tags(interaction, current)

    @remove_tag.autocomplete("tag")
    async def autocomplete_configured_forum_tags(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []

        guild_config = bot.config_store.get_guild_config(interaction.guild.id)
        if guild_config is None:
            return []

        short_name = str(getattr(interaction.namespace, "short_name", "") or "").strip()
        if not short_name:
            return []

        try:
            forum_channel = await bot.get_forum_channel(guild_config)
            manga = bot.get_manga_entry(guild_config, short_name)
        except COMMAND_ERRORS:
            return []

        configured_tag_names = {
            tag.id: tag.name for tag in forum_channel.available_tags if tag.id in set(manga.forum_tag_ids)
        }
        current_lower = current.casefold()
        return [
            app_commands.Choice(name=tag_name, value=tag_name)
            for tag_name in configured_tag_names.values()
            if current_lower in tag_name.casefold()
        ][:25]

    @add_right.autocomplete("command")
    @remove_right.autocomplete("command")
    async def autocomplete_managed_commands(
        _interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return autocomplete_managed_command_names(current)

    @manga_group.command(name="test", description="Send a test post to the configured forum channel.")
    async def test_manga(interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await bot.send_interaction_message(interaction, "This command can only be used in a server.")
            return

        await bot.ensure_command_access(interaction, "test")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await bot.send_test_announcement(interaction.guild.id)
        except COMMAND_ERRORS as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        await interaction.followup.send("Test post sent.", ephemeral=True)

    bot.tree.add_command(manga_group)

    @bot.tree.error
    async def on_app_command_error(
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, app_commands.CheckFailure):
            await bot.send_interaction_message(interaction, str(error))
            return
        LOGGER.exception("Slash command failed.", exc_info=error)
        await bot.send_interaction_message(
            interaction,
            "The command failed. Check the bot logs for details.",
        )


def _format_command_roles(guild_config) -> str:
    if not guild_config.command_role_ids:
        return "No extra role-based command access configured."
    return "\n".join(
        f"- `{command_name}` -> " + ", ".join(f"<@&{role_id}>" for role_id in role_ids)
        for command_name, role_ids in sorted(guild_config.command_role_ids.items())
    )
