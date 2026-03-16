from __future__ import annotations

from discord import app_commands

MANAGED_COMMANDS: dict[str, str] = {
    "set-channel": "Set the announcement forum channel.",
    "add-manga": "Add or update a manga feed.",
    "remove-manga": "Remove a manga feed.",
    "set-admin": "Set the admin error channel.",
    "add-tag": "Add a forum tag to a manga.",
    "remove-tag": "Remove a forum tag from a manga.",
    "test": "Send a test post.",
}

COMMAND_ALIASES = {
    "set-channel": "set-channel",
    "add": "add-manga",
    "add-manga": "add-manga",
    "remove": "remove-manga",
    "remove-manga": "remove-manga",
    "set-admin": "set-admin",
    "add-tag": "add-tag",
    "remove-tag": "remove-tag",
    "test": "test",
}


def normalize_managed_command_name(raw_command_name: str) -> str:
    normalized = raw_command_name.strip().casefold()
    command_name = COMMAND_ALIASES.get(normalized)
    if command_name is None:
        supported = ", ".join(f"`{name}`" for name in sorted(MANAGED_COMMANDS))
        raise ValueError(f"Unknown command: {raw_command_name}. Supported commands: {supported}.")
    return command_name


def autocomplete_managed_command_names(current: str) -> list[app_commands.Choice[str]]:
    current_name = current.strip().casefold()
    return [
        app_commands.Choice(name=name, value=name)
        for name in sorted(MANAGED_COMMANDS)
        if current_name in name.casefold()
    ][:25]
