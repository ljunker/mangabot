from __future__ import annotations

import logging

from .bot import MangaBot
from .config import load_settings
from .database import ConfigStore
from .state import StateStore

LOGGER = logging.getLogger("mangabot")


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main() -> None:
    configure_logging()
    settings = load_settings()
    config_store = ConfigStore(settings.database_path)
    imported_count = config_store.bootstrap_from_file(
        settings.manga_config_path,
        legacy_forum_channel_id=settings.legacy_forum_channel_id,
    )
    if imported_count:
        LOGGER.info("Imported %d guild configuration(s) from %s.", imported_count, settings.manga_config_path)

    guild_configs = config_store.list_guild_configs()
    legacy_scope = next((config.scope_key for config in guild_configs if config.guild_id is None), None)
    state_store = StateStore(settings.state_path, legacy_scope=legacy_scope)
    client = MangaBot(settings=settings, config_store=config_store, state_store=state_store)
    try:
        client.run(settings.discord_token, log_handler=None)
    finally:
        config_store.close()


if __name__ == "__main__":
    main()
