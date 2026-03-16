from __future__ import annotations

# pylint: disable=protected-access,too-few-public-methods,too-many-arguments

import unittest
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import ClientResponseError, web
from multidict import MultiDict
from yarl import URL

from mangabot.config import ForumTagCatalog, ForumTagOption, GuildConfig, MangaEntry, WebSettings
from mangabot.models import AnnouncementRecord, BotRuntimeStatus
from mangabot.web import COOKIE_NAME, CachedGuilds, SessionStore, SessionData, WebInterface


def make_client_error(status: int) -> ClientResponseError:
    request_info = SimpleNamespace(real_url=URL("https://discord.com/api"))
    return ClientResponseError(request_info, (), status=status, message="error", headers=None)


class FakeResponse:
    def __init__(self, *, status: int = 200, json_data=None):
        self.status = status
        self._json_data = json_data

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise make_client_error(self.status)

    async def json(self):
        return self._json_data


class FakeHTTPSession:
    def __init__(self, *, get_responses=None, post_responses=None):
        self.get_responses = list(get_responses or [])
        self.post_responses = list(post_responses or [])
        self.get_calls = []
        self.post_calls = []

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self.get_responses.pop(0)

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self.post_responses.pop(0)


class FakeConfigStore:
    def __init__(self) -> None:
        self.configs: dict[int, GuildConfig] = {}
        self.announcements: list[AnnouncementRecord] = []
        self.updated_settings: list[tuple[int, int]] = []
        self.admin_updates: list[tuple[int, int | None]] = []
        self.added_mangas: list[tuple[int, str, str]] = []
        self.deleted_mangas: list[tuple[int, str]] = []
        self.tag_updates: list[tuple[int, str, list[int]]] = []

    def list_guild_configs(self) -> list[GuildConfig]:
        return list(self.configs.values())

    def get_guild_config(self, guild_id: int) -> GuildConfig | None:
        return self.configs.get(guild_id)

    def upsert_guild_config(self, guild_id: int, forum_channel_id: int) -> None:
        existing = self.configs.get(guild_id)
        mangas = [] if existing is None else existing.mangas
        self.configs[guild_id] = GuildConfig(f"guild:{guild_id}", guild_id, forum_channel_id, None if existing is None else existing.admin_channel_id, mangas)
        self.updated_settings.append((guild_id, forum_channel_id))

    def set_admin_channel_id(self, guild_id: int, admin_channel_id: int | None) -> None:
        config = self.configs[guild_id]
        self.configs[guild_id] = GuildConfig(config.scope_key, guild_id, config.forum_channel_id, admin_channel_id, config.mangas)
        self.admin_updates.append((guild_id, admin_channel_id))

    def add_manga(self, guild_id: int, short_name: str, url: str) -> None:
        config = self.configs[guild_id]
        mangas = [*config.mangas, MangaEntry(short_name, url, [])]
        self.configs[guild_id] = GuildConfig(config.scope_key, guild_id, config.forum_channel_id, config.admin_channel_id, mangas)
        self.added_mangas.append((guild_id, short_name, url))

    def remove_manga(self, guild_id: int, short_name: str) -> None:
        config = self.configs[guild_id]
        mangas = [manga for manga in config.mangas if manga.short_name != short_name]
        self.configs[guild_id] = GuildConfig(config.scope_key, guild_id, config.forum_channel_id, config.admin_channel_id, mangas)
        self.deleted_mangas.append((guild_id, short_name))

    def set_manga_forum_tag_ids(self, guild_id: int, short_name: str, tag_ids: list[int]) -> None:
        config = self.configs[guild_id]
        mangas = [
            MangaEntry(manga.short_name, manga.url, tag_ids if manga.short_name == short_name else manga.forum_tag_ids)
            for manga in config.mangas
        ]
        self.configs[guild_id] = GuildConfig(config.scope_key, guild_id, config.forum_channel_id, config.admin_channel_id, mangas)
        self.tag_updates.append((guild_id, short_name, tag_ids))

    def list_recent_announcements(self, *, limit: int = 20, guild_id: int | None = None) -> list[AnnouncementRecord]:
        records = self.announcements
        if guild_id is not None:
            records = [record for record in records if record.guild_id == guild_id]
        return records[:limit]


class FakeRequest:
    def __init__(
        self,
        *,
        cookies=None,
        query=None,
        match_info=None,
        headers=None,
        post_data=None,
    ) -> None:
        self.cookies = cookies or {}
        self.query = query or {}
        self.match_info = match_info or {}
        self.headers = headers or {}
        self._post_data = post_data or MultiDict()

    async def post(self):
        return self._post_data


class WebBehaviourTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.store = FakeConfigStore()
        self.store.configs[7] = GuildConfig(
            "guild:7",
            7,
            100,
            200,
            [MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", [1])],
        )
        self.store.announcements = [
            AnnouncementRecord(
                id=1,
                scope_key="guild:7",
                guild_id=7,
                short_name="one-piece",
                manga_title="One Piece",
                chapter_title="Chapter 1176",
                chapter_url="https://mangapill.com/chapters/2-11176000/one-piece-chapter-1176",
                thread_id=999,
                is_test=False,
                created_at="2026-03-16T10:00:00+00:00",
            )
        ]
        self.runtime_status = BotRuntimeStatus(
            started_at="2026-03-16T09:00:00+00:00",
            ready=True,
            configured_guild_count=1,
            connected_guild_count=1,
            poll_in_progress=False,
            last_poll_started_at="2026-03-16T09:59:00+00:00",
            last_poll_finished_at="2026-03-16T10:00:00+00:00",
            last_successful_poll_at="2026-03-16T10:00:00+00:00",
            last_poll_error=None,
            last_announcement_at="2026-03-16T10:00:00+00:00",
        )
        self.settings = WebSettings(
            host="127.0.0.1",
            port=8080,
            session_secret="secret",
            discord_client_id="client",
            discord_client_secret="client-secret",
            discord_oauth_redirect_uri="http://localhost/oauth/callback",
        )
        self.interface = WebInterface(
            self.settings,
            self.store,
            FakeHTTPSession(),
            get_bot_guild_ids=lambda: {7},
            get_runtime_status=lambda: self.runtime_status,
            list_forum_tags=AsyncMock(
                return_value=ForumTagCatalog(tags=[ForumTagOption(1, "New", False)], requires_tag=False)
            ),
            validate_admin_channel=AsyncMock(),
            validate_forum_channel=AsyncMock(),
            send_test_announcement=AsyncMock(),
        )

    def _login_cookie(self) -> tuple[str, SessionData]:
        cookie = self.interface._sessions.create_session(
            user_id="1",
            username="lj",
            avatar_url=None,
            access_token="token",
            expires_in=3600,
        )
        session = self.interface._sessions.load_session(cookie)
        assert session is not None
        return cookie, session

    async def test_session_store_lifecycle(self) -> None:
        store = SessionStore("secret")
        state = store.create_oauth_state()
        self.assertTrue(store.consume_oauth_state(state))
        self.assertFalse(store.consume_oauth_state(state))

        cookie = store.create_session(
            user_id="1",
            username="tester",
            avatar_url=None,
            access_token="token",
            expires_in=60,
        )
        self.assertIsNotNone(store.load_session(cookie))
        self.assertIsNone(store.load_session("bad"))
        store.destroy_session(cookie)
        self.assertIsNone(store.load_session(cookie))

    async def test_handle_index_health_status_and_login_paths(self) -> None:
        response = await self.interface._handle_index(FakeRequest())
        self.assertIn("Sign in with Discord", response.text)

        health = await self.interface._handle_health(FakeRequest())
        self.assertEqual(health.status, 200)

        status = await self.interface._handle_status(FakeRequest())
        self.assertIn("Mangabot Status", status.text)

        with self.assertRaises(web.HTTPFound) as login_redirect:
            await self.interface._handle_login(FakeRequest())
        self.assertIn("discord.com/oauth2/authorize", login_redirect.exception.location)

    async def test_start_and_close_registers_web_routes(self) -> None:
        fake_runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock())
        fake_site = SimpleNamespace(start=AsyncMock())
        with patch("mangabot.web.web.AppRunner", return_value=fake_runner), patch(
            "mangabot.web.web.TCPSite", return_value=fake_site
        ):
            await self.interface.start()
            await self.interface.close()

        fake_runner.setup.assert_awaited_once()
        fake_site.start.assert_awaited_once()
        fake_runner.cleanup.assert_awaited_once()

    async def test_handle_index_for_logged_in_session_and_rate_limits(self) -> None:
        cookie, _session = self._login_cookie()
        self.interface._fetch_user_guilds = AsyncMock(return_value=[{"id": "7", "owner": True, "name": "Guild"}])
        self.interface._load_dashboard_configs = AsyncMock(
            return_value=(
                self.store.configs,
                {7},
                {7: ForumTagCatalog(tags=[ForumTagOption(1, "New", False)], requires_tag=False)},
                {7: self.store.announcements},
            )
        )
        response = await self.interface._handle_index(FakeRequest(cookies={COOKIE_NAME: cookie}))
        self.assertIn("Guild", response.text)
        self.assertIn("Control Panel", response.text)

        self.interface._fetch_user_guilds = AsyncMock(side_effect=make_client_error(HTTPStatus.TOO_MANY_REQUESTS))
        warning_response = await self.interface._handle_index(FakeRequest(cookies={COOKIE_NAME: cookie}))
        self.assertIn("rate limiting guild lookups", warning_response.text)

        self.interface._fetch_user_guilds = AsyncMock(side_effect=make_client_error(HTTPStatus.UNAUTHORIZED))
        with self.assertRaises(web.HTTPFound):
            await self.interface._handle_index(FakeRequest(cookies={COOKIE_NAME: cookie}))

    async def test_oauth_callback_success_and_invalid_state(self) -> None:
        self.interface._exchange_code = AsyncMock(return_value={"access_token": "token", "expires_in": 3600})
        self.interface._fetch_current_user = AsyncMock(return_value={"id": "1", "username": "lj", "avatar": "abc"})
        self.interface._fetch_user_guilds = AsyncMock(return_value=[{"id": "7", "owner": True, "name": "Guild"}])
        state = self.interface._sessions.create_oauth_state()

        request = FakeRequest(query={"state": state, "code": "auth-code"})
        with self.assertRaises(web.HTTPFound) as redirect:
            await self.interface._handle_oauth_callback(request)
        self.assertIn("Signed+in+with+Discord.", redirect.exception.location)
        self.assertIn(COOKIE_NAME, redirect.exception.cookies)

        with self.assertRaises(web.HTTPFound) as invalid_redirect:
            await self.interface._handle_oauth_callback(FakeRequest(query={"state": "bad", "code": "x"}))
        self.assertIn("Invalid+OAuth+callback+state.", invalid_redirect.exception.location)

        with self.assertRaises(web.HTTPFound) as error_redirect:
            await self.interface._handle_oauth_callback(FakeRequest(query={"error": "access_denied"}))
        self.assertIn("Discord+login+failed%3A+access_denied", error_redirect.exception.location)

    async def test_exchange_code_and_fetch_current_user(self) -> None:
        self.interface._http_session = FakeHTTPSession(
            post_responses=[FakeResponse(json_data={"access_token": "token"})],
            get_responses=[FakeResponse(json_data={"id": "1", "username": "lj"})],
        )

        token_payload = await self.interface._exchange_code("auth-code")
        user_payload = await self.interface._fetch_current_user("token")

        self.assertEqual(token_payload["access_token"], "token")
        self.assertEqual(user_payload["username"], "lj")

    async def test_fetch_user_guilds_uses_cache_and_handles_rate_limit(self) -> None:
        _, session = self._login_cookie()
        self.interface._http_session = FakeHTTPSession(
            get_responses=[
                FakeResponse(json_data=[{"id": "7", "owner": True, "name": "Guild"}]),
                FakeResponse(status=429),
            ]
        )

        guilds = await self.interface._fetch_user_guilds(session, allow_stale=False)
        self.assertEqual(guilds[0]["id"], "7")
        self.interface._guild_cache[session.session_id] = CachedGuilds(guilds=guilds, expires_at=0)
        stale = await self.interface._fetch_user_guilds(session)
        self.assertEqual(stale[0]["id"], "7")

    async def test_require_guild_access_and_action_response(self) -> None:
        cookie, session = self._login_cookie()
        self.interface._fetch_user_guilds = AsyncMock(return_value=[{"id": "7", "owner": True, "name": "Guild"}])

        request = FakeRequest(cookies={COOKIE_NAME: cookie}, match_info={"guild_id": "7"})
        loaded_session, guild_id = await self.interface._require_guild_access(request)
        self.assertEqual(loaded_session.session_id, session.session_id)
        self.assertEqual(guild_id, 7)

        with self.assertRaises(web.HTTPFound):
            await self.interface._action_response(FakeRequest(), session, 7, "Saved", "success")

        partial = await self.interface._action_response(
            FakeRequest(headers={"X-Mangabot-Partial": "1"}),
            session,
            7,
            "Saved",
            "success",
        )
        self.assertEqual(partial.status, 200)

        self.interface._fetch_user_guilds = AsyncMock(side_effect=make_client_error(HTTPStatus.TOO_MANY_REQUESTS))
        with self.assertRaises(web.HTTPFound):
            await self.interface._require_guild_access(request)

        self.interface._fetch_user_guilds = AsyncMock(return_value=[{"id": "8", "owner": False, "permissions": "0"}])
        with self.assertRaises(web.HTTPForbidden):
            await self.interface._require_guild_access(request)

    async def test_settings_manga_tag_delete_and_test_handlers(self) -> None:
        _cookie, session = self._login_cookie()
        self.interface._require_guild_access = AsyncMock(return_value=(session, 7))
        self.interface._fetch_user_guilds = AsyncMock(return_value=[{"id": "7", "owner": True, "name": "Guild"}])

        settings_request = FakeRequest(
            headers={"X-Mangabot-Partial": "1"},
            post_data=MultiDict(
                {
                    "csrf_token": session.csrf_token,
                    "forum_channel_id": "123",
                    "admin_channel_id": "234",
                }
            ),
        )
        settings_response = await self.interface._handle_update_settings(settings_request)
        self.assertEqual(settings_response.status, 200)
        self.assertEqual(self.store.updated_settings[-1], (7, 123))
        self.assertEqual(self.store.admin_updates[-1], (7, 234))

        add_request = FakeRequest(
            headers={"X-Mangabot-Partial": "1"},
            post_data=MultiDict(
                {
                    "csrf_token": session.csrf_token,
                    "short_name": "kagurabachi",
                    "url": "https://mangapill.com/manga/4596/kagurabachi",
                }
            ),
        )
        add_response = await self.interface._handle_add_manga(add_request)
        self.assertEqual(add_response.status, 200)
        self.assertEqual(self.store.added_mangas[-1][1], "kagurabachi")

        tag_request = FakeRequest(
            headers={"X-Mangabot-Partial": "1"},
            match_info={"short_name": "one-piece"},
            post_data=MultiDict([("csrf_token", session.csrf_token), ("forum_tag_ids", "1")]),
        )
        tag_response = await self.interface._handle_update_manga_tags(tag_request)
        self.assertEqual(tag_response.status, 200)
        self.assertEqual(self.store.tag_updates[-1], (7, "one-piece", [1]))

        delete_request = FakeRequest(
            headers={"X-Mangabot-Partial": "1"},
            match_info={"short_name": "one-piece"},
            post_data=MultiDict({"csrf_token": session.csrf_token}),
        )
        delete_response = await self.interface._handle_delete_manga(delete_request)
        self.assertEqual(delete_response.status, 200)
        self.assertEqual(self.store.deleted_mangas[-1], (7, "one-piece"))

        test_request = FakeRequest(
            headers={"X-Mangabot-Partial": "1"},
            post_data=MultiDict({"csrf_token": session.csrf_token}),
        )
        test_response = await self.interface._handle_send_test(test_request)
        self.assertEqual(test_response.status, 200)
        self.interface._send_test_announcement.assert_awaited_once_with(7)

    async def test_helper_rendering_and_validation_methods(self) -> None:
        self.assertIn("message=Saved", self.interface._message_url("Saved", level="success"))
        self.assertEqual(self.interface._render_flash("", "info"), "")
        self.assertTrue(self.interface._is_partial_request(FakeRequest(headers={"X-Mangabot-Partial": "1"})))
        self.assertTrue(self.interface._can_manage_guild({"owner": True}))
        self.assertTrue(self.interface._can_manage_guild({"permissions": "32"}))
        self.assertEqual(self.interface._parse_positive_int("5", "guild_id"), 5)
        self.assertIsNone(self.interface._parse_optional_positive_int("", "admin_channel_id"))
        self.assertEqual(self.interface._parse_positive_int_list(["1", "2"], "tags"), [1, 2])
        self.assertEqual(self.interface._avatar_url({"id": "1", "avatar": "abc"}), "https://cdn.discordapp.com/avatars/1/abc.png?size=128")
        self.assertIn("disable_guild_select=true", self.interface._build_bot_invite_url(7))
        self.assertIn("Open thread", self.interface._render_thread_link(guild_id=7, thread_id=9))
        self.assertEqual(self.interface._compute_health_level(self.runtime_status), "ok")
        self.assertEqual(self.interface._format_relative_timestamp(None), "never")
        self.assertIn("ago", self.interface._format_relative_timestamp("2026-03-16T09:59:00+00:00"))
        self.assertEqual(self.interface._format_relative_timestamp("bad"), "bad")
        self.assertEqual(self.interface._format_absolute_timestamp(None), "never")
        self.assertIn("No chapters posted yet", self.interface._render_recent_announcements(guild_id=7, recent_announcements=[]))
        self.assertIn("Control panel", self.interface._render_status_page(runtime_status=self.runtime_status, recent_announcements=self.store.announcements))
        self.assertIn("No manageable servers found", self.interface._render_dashboard_page(
            session=SessionData("s", "1", "lj", None, "token", 10.0, "csrf"),
            manageable_guilds=[],
            configs={},
            bot_guild_ids=set(),
            tag_catalogs={},
            recent_announcements={},
            runtime_status=self.runtime_status,
            message="Saved",
            level="success",
        ))
        self.assertIn("Invite the bot to load tags.", self.interface._render_manga_tag_form(
            guild_id=7,
            manga=MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", []),
            bot_present=False,
            tag_catalog=None,
            available_tag_ids=set(),
            csrf_token="csrf",
        ))
        self.assertIn("Forum tags could not be loaded", self.interface._render_manga_tag_form(
            guild_id=7,
            manga=MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", []),
            bot_present=True,
            tag_catalog=None,
            available_tag_ids=set(),
            csrf_token="csrf",
        ))
        self.assertIn("no available tags", self.interface._render_manga_tag_form(
            guild_id=7,
            manga=MangaEntry("one-piece", "https://mangapill.com/manga/2/one-piece", []),
            bot_present=True,
            tag_catalog=ForumTagCatalog(tags=[], requires_tag=False),
            available_tag_ids=set(),
            csrf_token="csrf",
        ))

        validated = self.interface._validate_selected_forum_tag_ids(
            [1, 1],
            ForumTagCatalog(tags=[ForumTagOption(1, "New", False)], requires_tag=False),
        )
        self.assertEqual(validated, [1])
        with self.assertRaises(web.HTTPBadRequest):
            self.interface._validate_selected_forum_tag_ids([], ForumTagCatalog(tags=[], requires_tag=True))
        with self.assertRaises(web.HTTPBadRequest):
            self.interface._parse_positive_int("bad", "guild_id")
        with self.assertRaises(web.HTTPBadRequest):
            self.interface._parse_positive_int("0", "guild_id")
        with self.assertRaises(web.HTTPForbidden):
            self.interface._require_csrf(SessionData("s", "1", "lj", None, "token", 10.0, "csrf"), "bad")

    async def test_logout_and_dashboard_config_loading_branches(self) -> None:
        cookie, _session = self._login_cookie()
        request = FakeRequest(cookies={COOKIE_NAME: cookie})
        with self.assertRaises(web.HTTPFound) as redirect:
            await self.interface._handle_logout(request)
        self.assertIn("Signed+out.", redirect.exception.location)

        self.interface._list_forum_tags = AsyncMock(side_effect=RuntimeError("boom"))
        configs, bot_guild_ids, tag_catalogs, recent = await self.interface._load_dashboard_configs()
        self.assertEqual(configs[7].guild_id, 7)
        self.assertEqual(bot_guild_ids, {7})
        self.assertEqual(tag_catalogs, {})
        self.assertEqual(recent[7][0].id, 1)
