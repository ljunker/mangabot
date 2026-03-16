from __future__ import annotations

# pylint: disable=too-many-lines

import hashlib
import hmac
import html
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from urllib.parse import quote, urlencode

from aiohttp import ClientResponseError, ClientSession, web

from .config import ForumTagCatalog, GuildConfig, MangaEntry, WebSettings
from .database import ConfigStore
from .models import AnnouncementRecord, BotRuntimeStatus

COOKIE_NAME = "mangabot_session"
DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_ADMINISTRATOR = 0x8
DISCORD_MANAGE_GUILD = 0x20
BOT_REQUIRED_PERMISSIONS = 309237713920


@dataclass(slots=True)
class SessionData:
    session_id: str
    user_id: str
    username: str
    avatar_url: str | None
    access_token: str
    expires_at: float
    csrf_token: str


@dataclass(slots=True)
class CachedGuilds:
    guilds: list[dict[str, object]]
    expires_at: float


class SessionStore:
    def __init__(self, secret: str) -> None:
        self._secret = secret.encode("utf-8")
        self._sessions: dict[str, SessionData] = {}
        self._oauth_states: dict[str, float] = {}

    def create_oauth_state(self) -> str:
        state = secrets.token_urlsafe(24)
        self._oauth_states[state] = time.time() + 600
        self._prune()
        return state

    def consume_oauth_state(self, state: str) -> bool:
        expires_at = self._oauth_states.pop(state, None)
        return expires_at is not None and expires_at > time.time()

    def create_session(  # pylint: disable=too-many-arguments
        self,
        *,
        user_id: str,
        username: str,
        avatar_url: str | None,
        access_token: str,
        expires_in: int,
    ) -> str:
        session_id = secrets.token_urlsafe(32)
        self._sessions[session_id] = SessionData(
            session_id=session_id,
            user_id=user_id,
            username=username,
            avatar_url=avatar_url,
            access_token=access_token,
            expires_at=time.time() + max(expires_in - 30, 60),
            csrf_token=secrets.token_urlsafe(24),
        )
        self._prune()
        return self._encode_cookie(session_id)

    def load_session(self, cookie_value: str | None) -> SessionData | None:
        session_id = self._decode_cookie(cookie_value)
        if session_id is None:
            return None

        session = self._sessions.get(session_id)
        if session is None or session.expires_at <= time.time():
            self._sessions.pop(session_id, None)
            return None
        return session

    def destroy_session(self, cookie_value: str | None) -> None:
        session_id = self._decode_cookie(cookie_value)
        if session_id is not None:
            self._sessions.pop(session_id, None)

    def _encode_cookie(self, session_id: str) -> str:
        signature = hmac.new(self._secret, session_id.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{session_id}.{signature}"

    def _decode_cookie(self, cookie_value: str | None) -> str | None:
        if not cookie_value or "." not in cookie_value:
            return None

        session_id, signature = cookie_value.rsplit(".", 1)
        expected_signature = hmac.new(
            self._secret, session_id.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected_signature):
            return None
        return session_id

    def _prune(self) -> None:
        now = time.time()
        self._sessions = {
            session_id: session
            for session_id, session in self._sessions.items()
            if session.expires_at > now
        }
        self._oauth_states = {
            state: expires_at
            for state, expires_at in self._oauth_states.items()
            if expires_at > now
        }


class WebInterface:  # pylint: disable=too-many-instance-attributes
    def __init__(  # pylint: disable=too-many-arguments
        self,
        settings: WebSettings,
        config_store: ConfigStore,
        http_session: ClientSession,
        *,
        get_bot_guild_ids: Callable[[], set[int]],
        get_runtime_status: Callable[[], BotRuntimeStatus],
        list_forum_tags: Callable[[int, int], Awaitable[ForumTagCatalog]],
        validate_admin_channel: Callable[[int, int], Awaitable[None]],
        validate_forum_channel: Callable[[int, int], Awaitable[None]],
        send_test_announcement: Callable[[int], Awaitable[None]],
    ) -> None:
        self._settings = settings
        self._config_store = config_store
        self._http_session = http_session
        self._get_bot_guild_ids = get_bot_guild_ids
        self._get_runtime_status = get_runtime_status
        self._list_forum_tags = list_forum_tags
        self._validate_admin_channel = validate_admin_channel
        self._validate_forum_channel = validate_forum_channel
        self._send_test_announcement = send_test_announcement
        self._sessions = SessionStore(settings.session_secret)
        self._guild_cache: dict[str, CachedGuilds] = {}
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def start(self) -> None:
        app = web.Application()
        app.add_routes(
            [
                web.get("/", self._handle_index),
                web.get("/health", self._handle_health),
                web.get("/status", self._handle_status),
                web.get("/login", self._handle_login),
                web.get("/oauth/callback", self._handle_oauth_callback),
                web.post("/logout", self._handle_logout),
                web.post("/guilds/{guild_id}/settings", self._handle_update_settings),
                web.post("/guilds/{guild_id}/test", self._handle_send_test),
                web.post("/guilds/{guild_id}/mangas", self._handle_add_manga),
                web.post("/guilds/{guild_id}/mangas/{short_name}/tags", self._handle_update_manga_tags),
                web.post("/guilds/{guild_id}/mangas/{short_name}/delete", self._handle_delete_manga),
            ]
        )
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._settings.host, self._settings.port)
        await self._site.start()

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def _handle_index(self, request: web.Request) -> web.Response:
        session = self._sessions.load_session(request.cookies.get(COOKIE_NAME))
        message = request.query.get("message", "").strip()
        level = request.query.get("level", "info").strip()
        if session is None:
            return self._html_response(
                self._render_logged_out_page(message=message, level=level),
            )

        try:
            guilds = await self._fetch_user_guilds(session)
        except ClientResponseError as exc:
            if exc.status == HTTPStatus.UNAUTHORIZED:
                return self._logout_redirect(
                    request,
                    "Your Discord session expired. Please sign in again.",
                    level="error",
                )
            if exc.status == HTTPStatus.TOO_MANY_REQUESTS:
                return self._html_response(
                    self._render_page(
                        title="Mangabot Control Panel",
                        body="""
                        <section class="panel">
                          <h1>Mangabot Control Panel</h1>
                          <p>Discord is rate limiting guild lookups right now. Wait a few seconds and reload.</p>
                        </section>
                        """,
                        message=message or "Discord rate limit hit while loading your servers.",
                        level="warning",
                    )
                )
            raise

        manageable_guilds = [
            guild
            for guild in guilds
            if self._can_manage_guild(guild)
        ]
        configs, bot_guild_ids, tag_catalogs, recent_announcements = await self._load_dashboard_configs()
        return self._html_response(
            self._render_dashboard_page(
                session=session,
                manageable_guilds=manageable_guilds,
                configs=configs,
                bot_guild_ids=bot_guild_ids,
                tag_catalogs=tag_catalogs,
                recent_announcements=recent_announcements,
                runtime_status=self._get_runtime_status(),
                message=message,
                level=level,
            )
        )

    async def _handle_health(self, _request: web.Request) -> web.Response:
        runtime_status = self._get_runtime_status()
        recent_announcements = self._config_store.list_recent_announcements(limit=5)
        return web.json_response(
            {
                "status": self._compute_health_level(runtime_status),
                "runtime": self._runtime_status_payload(runtime_status),
                "recent_announcements": [
                    self._announcement_payload(record)
                    for record in recent_announcements
                ],
            }
        )

    async def _handle_status(self, _request: web.Request) -> web.Response:
        runtime_status = self._get_runtime_status()
        recent_announcements = self._config_store.list_recent_announcements(limit=20)
        body = self._render_status_page(
            runtime_status=runtime_status,
            recent_announcements=recent_announcements,
        )
        return self._html_response(
            self._render_page(
                title="Mangabot Status",
                body=body,
                message="",
                level="info",
            )
        )

    async def _handle_login(self, _request: web.Request) -> web.StreamResponse:
        state = self._sessions.create_oauth_state()
        params = urlencode(
            {
                "client_id": self._settings.discord_client_id,
                "response_type": "code",
                "redirect_uri": self._settings.discord_oauth_redirect_uri,
                "scope": "identify guilds",
                "state": state,
            }
        )
        raise web.HTTPFound(f"https://discord.com/oauth2/authorize?{params}")

    async def _handle_oauth_callback(self, request: web.Request) -> web.StreamResponse:
        error = request.query.get("error")
        if error:
            raise web.HTTPFound(self._message_url(f"Discord login failed: {error}", level="error"))

        state = request.query.get("state", "")
        code = request.query.get("code", "")
        if not state or not code or not self._sessions.consume_oauth_state(state):
            raise web.HTTPFound(self._message_url("Invalid OAuth callback state.", level="error"))

        token_payload = await self._exchange_code(code)
        user_payload = await self._fetch_current_user(token_payload["access_token"])
        cookie_value = self._sessions.create_session(
            user_id=str(user_payload["id"]),
            username=str(user_payload["username"]),
            avatar_url=self._avatar_url(user_payload),
            access_token=str(token_payload["access_token"]),
            expires_in=int(token_payload.get("expires_in", 3600)),
        )
        session = self._sessions.load_session(cookie_value)
        if session is not None:
            try:
                guilds = await self._fetch_user_guilds(session, allow_stale=False)
                self._store_guild_cache(session.session_id, guilds)
            except ClientResponseError as exc:
                if exc.status != HTTPStatus.TOO_MANY_REQUESTS:
                    raise

        response = web.HTTPFound(self._message_url("Signed in with Discord.", level="success"))
        response.set_cookie(
            COOKIE_NAME,
            cookie_value,
            httponly=True,
            samesite="Lax",
            max_age=3600,
        )
        raise response

    async def _handle_logout(self, request: web.Request) -> web.StreamResponse:
        return self._logout_redirect(request, "Signed out.", level="success")

    async def _handle_update_settings(self, request: web.Request) -> web.StreamResponse:
        session, guild_id = await self._require_guild_access(request)
        form = await request.post()
        self._require_csrf(session, form.get("csrf_token"))

        try:
            existing_config = self._config_store.get_guild_config(guild_id)
            forum_channel_id = self._parse_positive_int(form.get("forum_channel_id"), "forum_channel_id")
            admin_channel_id = self._parse_optional_positive_int(form.get("admin_channel_id"), "admin_channel_id")
            bot_guild_ids = self._get_bot_guild_ids()
            bot_present = guild_id in bot_guild_ids
            if bot_present:
                await self._validate_forum_channel(guild_id, forum_channel_id)
                if admin_channel_id is not None:
                    await self._validate_admin_channel(guild_id, admin_channel_id)
            self._config_store.upsert_guild_config(guild_id, forum_channel_id)
            self._config_store.set_admin_channel_id(guild_id, admin_channel_id)
            message = "Guild settings saved."
            if existing_config is not None and existing_config.forum_channel_id != forum_channel_id:
                message += " Existing manga tags were cleared because they belong to the previous channel."
            if not bot_present:
                message += " Invite the bot to this server before announcements will work."
                message += " Manga tags become configurable once the bot can read the forum."
            return await self._action_response(request, session, guild_id, message, "success")
        except web.HTTPException:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return await self._action_response(request, session, guild_id, str(exc), "error")

    async def _handle_add_manga(self, request: web.Request) -> web.StreamResponse:
        session, guild_id = await self._require_guild_access(request)
        form = await request.post()
        self._require_csrf(session, form.get("csrf_token"))

        short_name = str(form.get("short_name", "")).strip()
        url = str(form.get("url", "")).strip()
        try:
            self._config_store.add_manga(guild_id, short_name, url)
            message = f"Saved manga '{short_name}'."
            guild_config = self._config_store.get_guild_config(guild_id)
            if guild_config is not None and guild_id in self._get_bot_guild_ids():
                try:
                    tag_catalog = await self._list_forum_tags(guild_id, guild_config.forum_channel_id)
                except Exception:  # pylint: disable=broad-exception-caught
                    tag_catalog = None
                if tag_catalog is not None and tag_catalog.requires_tag:
                    message += " Set at least one forum tag for it before posting."
            return await self._action_response(
                request,
                session,
                guild_id,
                message,
                "success",
            )
        except web.HTTPException:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return await self._action_response(request, session, guild_id, str(exc), "error")

    async def _handle_update_manga_tags(self, request: web.Request) -> web.StreamResponse:
        session, guild_id = await self._require_guild_access(request)
        form = await request.post()
        self._require_csrf(session, form.get("csrf_token"))

        short_name = request.match_info["short_name"]
        try:
            guild_config = self._config_store.get_guild_config(guild_id)
            if guild_config is None:
                raise web.HTTPBadRequest(text="Save the guild settings first so the bot knows which forum channel to use.")

            tag_catalog = await self._list_forum_tags(guild_id, guild_config.forum_channel_id)
            tag_ids = self._validate_selected_forum_tag_ids(
                self._parse_positive_int_list(form.getall("forum_tag_ids", []), "forum_tag_ids"),
                tag_catalog,
            )
            if not any(manga.short_name == short_name for manga in guild_config.mangas):
                raise web.HTTPBadRequest(text=f"Unknown manga: {short_name}")
            self._config_store.set_manga_forum_tag_ids(guild_id, short_name, tag_ids)
            return await self._action_response(
                request,
                session,
                guild_id,
                f"Saved tags for manga '{short_name}'.",
                "success",
            )
        except web.HTTPException:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return await self._action_response(request, session, guild_id, str(exc), "error")

    async def _handle_send_test(self, request: web.Request) -> web.StreamResponse:
        session, guild_id = await self._require_guild_access(request)
        form = await request.post()
        self._require_csrf(session, form.get("csrf_token"))

        try:
            await self._send_test_announcement(guild_id)
            return await self._action_response(
                request,
                session,
                guild_id,
                "Test announcement sent.",
                "success",
            )
        except web.HTTPException:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return await self._action_response(request, session, guild_id, str(exc), "error")

    async def _handle_delete_manga(self, request: web.Request) -> web.StreamResponse:
        session, guild_id = await self._require_guild_access(request)
        form = await request.post()
        self._require_csrf(session, form.get("csrf_token"))

        short_name = request.match_info["short_name"]
        try:
            self._config_store.remove_manga(guild_id, short_name)
            return await self._action_response(
                request,
                session,
                guild_id,
                f"Removed manga '{short_name}'.",
                "success",
            )
        except web.HTTPException:
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return await self._action_response(request, session, guild_id, str(exc), "error")

    async def _require_guild_access(self, request: web.Request) -> tuple[SessionData, int]:
        session = self._sessions.load_session(request.cookies.get(COOKIE_NAME))
        if session is None:
            raise web.HTTPFound(self._message_url("Please sign in first.", level="error"))

        guild_id = self._parse_positive_int(request.match_info["guild_id"], "guild_id")
        try:
            guilds = await self._fetch_user_guilds(session)
        except ClientResponseError as exc:
            if exc.status == HTTPStatus.UNAUTHORIZED:
                raise web.HTTPFound(self._message_url("Your Discord session expired. Please sign in again.", level="error")) from exc
            if exc.status == HTTPStatus.TOO_MANY_REQUESTS:
                raise web.HTTPFound(self._message_url("Discord is rate limiting server checks. Wait a few seconds and try again.", level="warning")) from exc
            raise
        allowed_guild_ids = {
            self._parse_positive_int(guild["id"], "guild id")
            for guild in guilds
            if self._can_manage_guild(guild)
        }
        if guild_id not in allowed_guild_ids:
            raise web.HTTPForbidden(text="You do not have permission to manage this guild.")

        return session, guild_id

    async def _exchange_code(self, code: str) -> dict[str, object]:
        async with self._http_session.post(
            f"{DISCORD_API_BASE}/oauth2/token",
            data={
                "client_id": self._settings.discord_client_id,
                "client_secret": self._settings.discord_client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.discord_oauth_redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def _fetch_current_user(self, access_token: str) -> dict[str, object]:
        async with self._http_session.get(
            f"{DISCORD_API_BASE}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"},
        ) as response:
            response.raise_for_status()
            return await response.json()

    async def _fetch_user_guilds(
        self,
        session: SessionData,
        *,
        allow_stale: bool = True,
    ) -> list[dict[str, object]]:
        cached = self._guild_cache.get(session.session_id)
        now = time.time()
        if cached is not None and cached.expires_at > now:
            return cached.guilds

        async with self._http_session.get(
            f"{DISCORD_API_BASE}/users/@me/guilds",
            headers={"Authorization": f"Bearer {session.access_token}"},
        ) as response:
            if response.status == HTTPStatus.TOO_MANY_REQUESTS and cached is not None and allow_stale:
                return cached.guilds
            response.raise_for_status()
            payload = await response.json()
        if not isinstance(payload, list):
            raise ValueError("Discord guild payload must be a list.")
        guilds = [guild for guild in payload if isinstance(guild, dict)]
        self._store_guild_cache(session.session_id, guilds)
        return guilds

    def _render_logged_out_page(self, *, message: str, level: str) -> str:
        return self._render_page(
            title="Mangabot Control Panel",
            body="""
            <section class="panel">
              <h1>Mangabot Control Panel</h1>
              <p>Sign in with Discord to manage manga subscriptions per server.</p>
              <a class="button" href="/login">Sign in with Discord</a>
            </section>
            """,
            message=message,
            level=level,
        )

    def _render_dashboard_page(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        session: SessionData,
        manageable_guilds: list[dict[str, object]],
        configs: dict[int, GuildConfig],
        bot_guild_ids: set[int],
        tag_catalogs: dict[int, ForumTagCatalog],
        recent_announcements: dict[int, list[AnnouncementRecord]],
        runtime_status: BotRuntimeStatus,
        message: str,
        level: str,
    ) -> str:
        configured_guild_count = len(configs)
        connected_guild_count = len(bot_guild_ids)
        guild_sections = []
        for guild in manageable_guilds:
            guild_id = self._parse_positive_int(guild["id"], "guild id")
            config = configs.get(guild_id)
            bot_present = guild_id in bot_guild_ids
            guild_sections.append(
                self._render_guild_card(
                    guild=guild,
                    config=config,
                    bot_present=bot_present,
                    tag_catalog=tag_catalogs.get(guild_id),
                    recent_announcements=recent_announcements.get(guild_id, []),
                    csrf_token=session.csrf_token,
                )
            )

        if not guild_sections:
            guild_sections.append(
                """
                <section class="panel">
                  <h2>No manageable servers found</h2>
                  <p>Your Discord account needs either server ownership, Administrator, or Manage Server permissions.</p>
                </section>
                """
            )

        avatar = (
            f'<img class="avatar" src="{html.escape(session.avatar_url)}" alt="Avatar" />'
            if session.avatar_url
            else '<div class="avatar avatar-fallback"></div>'
        )
        body = f"""
        <section class="panel header">
          <div class="header-row">
            <div>
              <h1>Mangabot Control Panel</h1>
              <p>Manage forum targets and manga subscriptions for every Discord server this bot should publish into.</p>
            </div>
            <form method="post" action="/logout">
              <button class="button secondary" type="submit">Sign out</button>
            </form>
          </div>
          <div class="user-row">
            {avatar}
            <div>
              <strong>{html.escape(session.username)}</strong><br />
              <span class="muted">Signed in with Discord</span>
            </div>
          </div>
        </section>
        {self._render_setup_panel(
            configured_guild_count=configured_guild_count,
            connected_guild_count=connected_guild_count,
            runtime_status=runtime_status,
        )}
        {''.join(guild_sections)}
        """
        return self._render_page(
            title="Mangabot Control Panel",
            body=body,
            message=message,
            level=level,
        )

    def _render_setup_panel(
        self,
        *,
        configured_guild_count: int,
        connected_guild_count: int,
        runtime_status: BotRuntimeStatus,
    ) -> str:
        health_level = self._compute_health_level(runtime_status)
        return f"""
        <section class="panel" id="setup-panel">
          <div class="guild-header">
            <div>
              <h2>Setup</h2>
              <p class="muted">Invite the bot, save the forum channel, then add mangas for each server.</p>
            </div>
            <div class="guild-actions">
              <a class="button secondary" href="/status">Status</a>
              <a class="button" href="{html.escape(self._build_bot_invite_url())}" target="_blank" rel="noreferrer">Invite bot</a>
            </div>
          </div>
          <div class="setup-grid">
            <div class="setup-card">
              <strong>{configured_guild_count}</strong><br />
              <span class="muted">Configured servers</span>
            </div>
            <div class="setup-card">
              <strong>{connected_guild_count}</strong><br />
              <span class="muted">Servers where the bot is already present</span>
            </div>
            <div class="setup-card">
              <strong class="status-{html.escape(health_level)}">{html.escape(health_level.upper())}</strong><br />
              <span class="muted">Current bot health</span>
            </div>
            <div class="setup-card">
              <strong>{html.escape(self._format_relative_timestamp(runtime_status.last_successful_poll_at))}</strong><br />
              <span class="muted">Last successful poll</span>
            </div>
          </div>
          <ol class="setup-list">
            <li>Invite the bot to a new server from here or with the per-server invite button below.</li>
            <li>Save the target forum channel ID for that server.</li>
            <li>Add one or more Mangapill URLs to start polling.</li>
          </ol>
        </section>
        """

    def _render_guild_card(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        guild: dict[str, object],
        config: GuildConfig | None,
        bot_present: bool,
        tag_catalog: ForumTagCatalog | None,
        recent_announcements: list[AnnouncementRecord],
        csrf_token: str,
    ) -> str:
        guild_id = self._parse_positive_int(guild["id"], "guild id")
        forum_channel_id = "" if config is None else str(config.forum_channel_id)
        admin_channel_id = "" if config is None or config.admin_channel_id is None else str(config.admin_channel_id)
        invite_button = ""
        if not bot_present:
            invite_button = (
                f'<a class="button secondary" href="{html.escape(self._build_bot_invite_url(guild_id))}" '
                'target="_blank" rel="noreferrer">Invite to this server</a>'
            )
        manga_rows = ""
        if config and config.mangas:
            available_tag_ids = {tag.id for tag in tag_catalog.tags} if tag_catalog is not None else set()
            manga_rows = "".join(
                f"""
                <li class="manga-row">
                  <div>
                    <strong>{html.escape(manga.short_name)}</strong><br />
                    <span class="muted">{html.escape(manga.url)}</span>
                  </div>
                  <div class="manga-controls">
                    {self._render_manga_tag_form(
                        guild_id=guild_id,
                        manga=manga,
                        bot_present=bot_present,
                        tag_catalog=tag_catalog,
                        available_tag_ids=available_tag_ids,
                        csrf_token=csrf_token,
                    )}
                    <form method="post" action="/guilds/{guild_id}/mangas/{quote(manga.short_name, safe='')}/delete" data-async="true">
                      <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}" />
                      <button class="button secondary" type="submit">Remove</button>
                    </form>
                  </div>
                </li>
                """
                for manga in config.mangas
            )
        else:
            manga_rows = '<li class="empty-state">No mangas configured yet.</li>'

        bot_status = "Connected" if bot_present else "Not in this server yet"
        bot_status_class = "success" if bot_present else "warning"
        test_button = ""
        if config is not None and bot_present:
            test_button = f"""
            <button class="button secondary" type="submit" formaction="/guilds/{guild_id}/test" formmethod="post">
              Send test post
            </button>
            """
        recent_posts_html = self._render_recent_announcements(
            guild_id=guild_id,
            recent_announcements=recent_announcements,
        )
        return f"""
        <section class="panel guild-card" id="guild-card-{guild_id}" data-guild-id="{guild_id}">
          <div class="guild-header">
            <div>
              <h2>{html.escape(str(guild.get("name", guild_id)))}</h2>
              <p class="muted">Guild ID: {guild_id}</p>
            </div>
            <div class="guild-actions">
              <span class="pill {bot_status_class}">{bot_status}</span>
              {invite_button}
            </div>
          </div>
          <form class="settings-form" method="post" action="/guilds/{guild_id}/settings" data-async="true">
            <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}" />
            <label>
              Forum channel ID
              <input type="text" name="forum_channel_id" value="{html.escape(forum_channel_id)}" placeholder="123456789012345678" required />
            </label>
            <label>
              Admin channel ID
              <input type="text" name="admin_channel_id" value="{html.escape(admin_channel_id)}" placeholder="optional text channel id" />
            </label>
            <div class="settings-actions">
              <button class="button" type="submit">Save server settings</button>
              {test_button}
            </div>
          </form>
          <div class="manga-list">
            <h3>Manga subscriptions</h3>
            <ul>{manga_rows}</ul>
          </div>
          <form class="manga-form" method="post" action="/guilds/{guild_id}/mangas" data-async="true">
            <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}" />
            <label>
              Short name
              <input type="text" name="short_name" placeholder="one-piece" required />
            </label>
            <label>
              Manga URL
              <input type="url" name="url" placeholder="https://mangapill.com/manga/2/one-piece or https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177" required />
            </label>
            <button class="button" type="submit">Add manga</button>
          </form>
          {recent_posts_html}
        </section>
        """

    def _render_manga_tag_form(  # pylint: disable=too-many-arguments
        self,
        *,
        guild_id: int,
        manga: MangaEntry,
        bot_present: bool,
        tag_catalog: ForumTagCatalog | None,
        available_tag_ids: set[int],
        csrf_token: str,
    ) -> str:
        if not bot_present:
            return '<p class="muted manga-tag-note">Invite the bot to load tags.</p>'
        if tag_catalog is None:
            return '<p class="muted manga-tag-note">Forum tags could not be loaded right now.</p>'
        if not tag_catalog.tags:
            return '<p class="muted manga-tag-note">This forum channel has no available tags.</p>'

        missing_tag_ids = [str(tag_id) for tag_id in manga.forum_tag_ids if tag_id not in available_tag_ids]
        missing_note = ""
        if missing_tag_ids:
            missing_note = (
                '<p class="muted manga-tag-note">Missing saved tags: '
                + html.escape(", ".join(missing_tag_ids))
                + ".</p>"
            )
        required_note = (
            '<p class="muted manga-tag-note">At least one tag is required for this manga.</p>'
            if tag_catalog.requires_tag and not manga.forum_tag_ids
            else ""
        )
        select_options = "".join(
            f"""
            <option value="{tag.id}" {"selected" if tag.id in set(manga.forum_tag_ids) else ""}>
              {html.escape(tag.name)}
            </option>
            """
            for tag in tag_catalog.tags
        )
        return f"""
        <form class="manga-tag-form" method="post" action="/guilds/{guild_id}/mangas/{quote(manga.short_name, safe='')}/tags" data-async="true">
          <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}" />
          <label>
            Tags
            <select name="forum_tag_ids" multiple size="{min(max(len(tag_catalog.tags), 3), 6)}">
              {select_options}
            </select>
          </label>
          <p class="muted manga-tag-note">Ctrl/Cmd-click to select multiple tags.</p>
          <button class="button secondary" type="submit">Save tags</button>
          {required_note}
          {missing_note}
        </form>
        """

    def _render_page(self, *, title: str, body: str, message: str, level: str) -> str:
        banner = self._render_flash(message, level, extra_class="toast")

        return f"""<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{html.escape(title)}</title>
    <style>
      :root {{
        color-scheme: light;
        --bg: #f4efe6;
        --panel: #fffaf2;
        --ink: #1f1a17;
        --muted: #6a6159;
        --accent: #b04a1f;
        --accent-dark: #8f3611;
        --border: #d7c7b4;
        --success: #2d6a4f;
        --warning: #9c5b16;
        --error: #8f1d1d;
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0;
        font-family: "Iowan Old Style", "Palatino Linotype", serif;
        background: radial-gradient(circle at top, #fff8ec 0%, var(--bg) 55%, #e9dcc9 100%);
        color: var(--ink);
      }}
      main {{
        max-width: 1100px;
        margin: 0 auto;
        padding: 32px 20px 48px;
      }}
      .panel {{
        background: rgba(255, 250, 242, 0.94);
        border: 1px solid var(--border);
        border-radius: 18px;
        padding: 22px;
        box-shadow: 0 18px 40px rgba(76, 48, 23, 0.08);
        margin-bottom: 20px;
      }}
      .header-row, .guild-header, .user-row {{
        display: flex;
        gap: 16px;
        justify-content: space-between;
        align-items: center;
      }}
      .guild-actions {{
        display: flex;
        gap: 10px;
        align-items: center;
        flex-wrap: wrap;
        justify-content: flex-end;
      }}
      .user-row {{ justify-content: flex-start; margin-top: 18px; }}
      h1, h2, h3 {{ margin: 0 0 10px; }}
      p {{ margin: 0; line-height: 1.5; }}
      .muted {{ color: var(--muted); }}
      .button {{
        appearance: none;
        border: 0;
        border-radius: 999px;
        background: var(--accent);
        color: white;
        padding: 11px 18px;
        font: inherit;
        text-decoration: none;
        cursor: pointer;
      }}
      .button:hover {{ background: var(--accent-dark); }}
      .button.secondary {{
        background: transparent;
        color: var(--ink);
        border: 1px solid var(--border);
      }}
      .flash {{
        border-radius: 14px;
        padding: 14px 16px;
        margin-bottom: 18px;
        border: 1px solid var(--border);
        background: #fff4de;
      }}
      .flash.success {{ background: #edf7ef; color: var(--success); border-color: #bad8c4; }}
      .flash.error {{ background: #fdeeee; color: var(--error); border-color: #e6baba; }}
      .flash.warning {{ background: #fff3e4; color: var(--warning); border-color: #ebcfaa; }}
      .toast-container {{
        position: fixed;
        top: 18px;
        right: 18px;
        z-index: 1000;
        width: min(360px, calc(100vw - 24px));
        pointer-events: none;
      }}
      .toast {{
        margin: 0 0 12px;
        box-shadow: 0 18px 40px rgba(76, 48, 23, 0.16);
        pointer-events: auto;
      }}
      .pill {{
        display: inline-block;
        border-radius: 999px;
        padding: 8px 12px;
        font-size: 0.92rem;
      }}
      .pill.success {{ background: #edf7ef; color: var(--success); }}
      .pill.warning {{ background: #fff3e4; color: var(--warning); }}
      .setup-grid {{
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 14px;
        margin-top: 18px;
      }}
      .setup-card {{
        background: white;
        border: 1px solid #eadfce;
        border-radius: 14px;
        padding: 16px;
      }}
      .setup-list {{
        margin: 18px 0 0;
        padding-left: 20px;
        line-height: 1.6;
      }}
      form {{ margin: 0; }}
      .settings-form, .manga-form {{
        display: grid;
        grid-template-columns: 1fr 1fr auto;
        gap: 14px;
        margin-top: 18px;
        align-items: end;
      }}
      .settings-actions {{
        display: flex;
        gap: 10px;
        flex-wrap: wrap;
        justify-content: flex-end;
      }}
      .manga-form {{ grid-template-columns: 1fr 2fr auto; }}
      label {{
        display: block;
        font-size: 0.95rem;
      }}
      input, select {{
        width: 100%;
        margin-top: 8px;
        padding: 11px 12px;
        border-radius: 12px;
        border: 1px solid var(--border);
        background: white;
        font: inherit;
      }}
      select[multiple] {{
        min-height: 120px;
      }}
      .manga-list {{ margin-top: 22px; }}
      .recent-posts {{ margin-top: 22px; }}
      ul {{
        list-style: none;
        padding: 0;
        margin: 14px 0 0;
        display: grid;
        gap: 12px;
      }}
      .manga-row {{
        display: flex;
        gap: 12px;
        justify-content: space-between;
        align-items: flex-start;
        padding: 14px;
        border-radius: 14px;
        background: white;
        border: 1px solid #eadfce;
      }}
      .manga-controls {{
        display: flex;
        gap: 12px;
        align-items: flex-start;
        justify-content: flex-end;
        flex-wrap: wrap;
      }}
      .manga-tag-form {{
        min-width: 260px;
      }}
      .manga-tag-note {{
        max-width: 260px;
        margin: 6px 0 0;
      }}
      .recent-post-row {{
        display: flex;
        justify-content: space-between;
        gap: 12px;
        align-items: flex-start;
        padding: 14px;
        border-radius: 14px;
        background: rgba(255,255,255,0.7);
        border: 1px solid #eadfce;
      }}
      .recent-post-meta {{
        text-align: right;
        white-space: nowrap;
      }}
      .status-ok {{ color: var(--success); }}
      .status-degraded {{ color: var(--warning); }}
      .status-error {{ color: var(--error); }}
      .status-grid {{
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 14px;
        margin-top: 18px;
      }}
      .status-list {{
        margin: 0;
        padding-left: 18px;
        line-height: 1.7;
      }}
      .empty-state {{
        padding: 14px;
        border-radius: 14px;
        background: rgba(255,255,255,0.65);
        color: var(--muted);
        border: 1px dashed var(--border);
      }}
      .avatar {{
        width: 48px;
        height: 48px;
        border-radius: 50%;
        object-fit: cover;
        border: 1px solid var(--border);
      }}
      .avatar-fallback {{
        background: linear-gradient(135deg, #d7c7b4, #f0d6b1);
      }}
      @media (max-width: 820px) {{
        .header-row, .guild-header, .user-row {{
          flex-direction: column;
          align-items: flex-start;
        }}
        .guild-actions {{
          justify-content: flex-start;
        }}
        .settings-form, .manga-form {{
          grid-template-columns: 1fr;
        }}
        .settings-actions {{
          justify-content: flex-start;
        }}
        .setup-grid {{
          grid-template-columns: 1fr;
        }}
        .status-grid {{
          grid-template-columns: 1fr;
        }}
        .manga-row {{
          flex-direction: column;
          align-items: flex-start;
        }}
        .recent-post-row {{
          flex-direction: column;
        }}
        .manga-controls {{
          width: 100%;
        }}
        .manga-tag-form {{
          min-width: 0;
          width: 100%;
        }}
      }}
    </style>
  </head>
  <body>
    <main>
      <div id="flash-container" class="toast-container">{banner}</div>
      {body}
    </main>
    <script>
      const scheduleToastCleanup = () => {{
        const flashContainer = document.getElementById("flash-container");
        if (!flashContainer) {{
          return;
        }}
        const toasts = flashContainer.querySelectorAll(".toast");
        toasts.forEach((toast) => {{
          if (toast.dataset.hideScheduled === "1") {{
            return;
          }}
          toast.dataset.hideScheduled = "1";
          window.setTimeout(() => {{
            toast.remove();
          }}, 4200);
        }});
      }};

      scheduleToastCleanup();

      document.addEventListener("submit", async (event) => {{
        const form = event.target;
        if (!(form instanceof HTMLFormElement) || form.dataset.async !== "true") {{
          return;
        }}

        event.preventDefault();
        const submitter = event.submitter;
        const action = submitter?.getAttribute("formaction") || form.action;
        const method = submitter?.getAttribute("formmethod") || form.method || "post";
        const formData = new FormData(form);

        try {{
          const response = await fetch(action, {{
            method: method.toUpperCase(),
            body: formData,
            headers: {{
              "X-Mangabot-Partial": "1",
              "Accept": "application/json"
            }}
          }});

          const contentType = response.headers.get("content-type") || "";
          if (response.redirected || !contentType.includes("application/json")) {{
            window.location.href = response.url;
            return;
          }}

          const payload = await response.json();
          const flashContainer = document.getElementById("flash-container");
          if (flashContainer && typeof payload.flash_html === "string") {{
            flashContainer.innerHTML = payload.flash_html;
            scheduleToastCleanup();
          }}

          const setupPanel = document.getElementById("setup-panel");
          if (setupPanel && typeof payload.setup_html === "string" && payload.setup_html) {{
            setupPanel.outerHTML = payload.setup_html;
          }}

          if (payload.guild_id && typeof payload.card_html === "string" && payload.card_html) {{
            const card = document.getElementById(`guild-card-${{payload.guild_id}}`);
            if (card) {{
              card.outerHTML = payload.card_html;
            }}
          }}
        }} catch (_error) {{
          const flashContainer = document.getElementById("flash-container");
          if (flashContainer) {{
            flashContainer.innerHTML = '<div class="flash error toast">Request failed. Please try again.</div>';
            scheduleToastCleanup();
          }}
        }}
      }});
    </script>
  </body>
</html>
"""

    def _logout_redirect(self, request: web.Request, message: str, *, level: str) -> web.HTTPFound:
        session = self._sessions.load_session(request.cookies.get(COOKIE_NAME))
        if session is not None:
            self._guild_cache.pop(session.session_id, None)
        self._sessions.destroy_session(request.cookies.get(COOKIE_NAME))
        response = web.HTTPFound(self._message_url(message, level=level))
        response.del_cookie(COOKIE_NAME)
        raise response

    def _message_url(self, message: str, *, level: str) -> str:
        return f"/?{urlencode({'message': message, 'level': level})}"

    def _html_response(self, html_text: str) -> web.Response:
        return web.Response(text=html_text, content_type="text/html")

    async def _action_response(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        request: web.Request,
        session: SessionData,
        guild_id: int,
        message: str,
        level: str,
    ) -> web.StreamResponse:
        if not self._is_partial_request(request):
            raise web.HTTPFound(self._message_url(message, level=level))

        manageable_guilds, configs, bot_guild_ids, tag_catalogs = await self._load_dashboard_state(session)
        recent_announcements = self._group_announcements_by_guild(
            self._config_store.list_recent_announcements(limit=200)
        )
        guild = next(
            (
                guild
                for guild in manageable_guilds
                if self._parse_positive_int(guild["id"], "guild id") == guild_id
            ),
            None,
        )

        card_html = ""
        if guild is not None:
            card_html = self._render_guild_card(
                guild=guild,
                config=configs.get(guild_id),
                bot_present=guild_id in bot_guild_ids,
                tag_catalog=tag_catalogs.get(guild_id),
                recent_announcements=recent_announcements.get(guild_id, []),
                csrf_token=session.csrf_token,
            )

        setup_html = self._render_setup_panel(
            configured_guild_count=len(configs),
            connected_guild_count=len(bot_guild_ids),
            runtime_status=self._get_runtime_status(),
        )
        return web.json_response(
            {
                "guild_id": guild_id,
                "card_html": card_html,
                "setup_html": setup_html,
                "flash_html": self._render_flash(message, level, extra_class="toast"),
            }
        )

    async def _load_dashboard_state(
        self,
        session: SessionData,
    ) -> tuple[list[dict[str, object]], dict[int, GuildConfig], set[int], dict[int, ForumTagCatalog]]:
        guilds = await self._fetch_user_guilds(session)
        manageable_guilds = [guild for guild in guilds if self._can_manage_guild(guild)]
        configs, bot_guild_ids, tag_catalogs, _recent_announcements = await self._load_dashboard_configs()
        return manageable_guilds, configs, bot_guild_ids, tag_catalogs

    async def _load_dashboard_configs(
        self,
    ) -> tuple[dict[int, GuildConfig], set[int], dict[int, ForumTagCatalog], dict[int, list[AnnouncementRecord]]]:
        configs = {
            config.guild_id: config
            for config in self._config_store.list_guild_configs()
            if config.guild_id is not None
        }
        bot_guild_ids = self._get_bot_guild_ids()
        tag_catalogs: dict[int, ForumTagCatalog] = {}
        for guild_id, config in configs.items():
            if guild_id not in bot_guild_ids:
                continue
            try:
                tag_catalogs[guild_id] = await self._list_forum_tags(guild_id, config.forum_channel_id)
            except Exception:  # pylint: disable=broad-exception-caught
                continue
        recent_announcements = self._group_announcements_by_guild(
            self._config_store.list_recent_announcements(limit=200)
        )
        return configs, bot_guild_ids, tag_catalogs, recent_announcements

    def _render_flash(self, message: str, level: str, *, extra_class: str = "") -> str:
        if not message:
            return ""
        classes = " ".join(
            class_name
            for class_name in ("flash", html.escape(level or "info"), extra_class.strip())
            if class_name
        )
        return f'<div class="{classes}">{html.escape(message)}</div>'

    def _is_partial_request(self, request: web.Request) -> bool:
        return request.headers.get("X-Mangabot-Partial") == "1"

    def _store_guild_cache(self, session_id: str, guilds: list[dict[str, object]]) -> None:
        self._guild_cache[session_id] = CachedGuilds(
            guilds=guilds,
            expires_at=time.time() + 30,
        )

    def _can_manage_guild(self, guild: dict[str, object]) -> bool:
        if bool(guild.get("owner")):
            return True

        permissions = int(str(guild.get("permissions", "0")))
        return bool(permissions & DISCORD_ADMINISTRATOR or permissions & DISCORD_MANAGE_GUILD)

    def _require_csrf(self, session: SessionData, submitted_token: str | None) -> None:
        if not submitted_token or not secrets.compare_digest(session.csrf_token, submitted_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")

    def _parse_positive_int(self, raw_value: object, field_name: str) -> int:
        try:
            value = int(str(raw_value).strip())
        except (TypeError, ValueError) as exc:
            raise web.HTTPBadRequest(text=f"{field_name} must be an integer.") from exc
        if value <= 0:
            raise web.HTTPBadRequest(text=f"{field_name} must be greater than zero.")
        return value

    def _parse_optional_positive_int(self, raw_value: object, field_name: str) -> int | None:
        if raw_value in (None, ""):
            return None
        return self._parse_positive_int(raw_value, field_name)

    def _parse_positive_int_list(self, raw_values: list[object], field_name: str) -> list[int]:
        return [self._parse_positive_int(raw_value, field_name) for raw_value in raw_values]

    def _validate_selected_forum_tag_ids(
        self,
        forum_tag_ids: list[int],
        tag_catalog: ForumTagCatalog,
    ) -> list[int]:
        selected_tag_ids = sorted(set(forum_tag_ids))
        available_tag_ids = {tag.id for tag in tag_catalog.tags}
        invalid_tag_ids = [str(tag_id) for tag_id in selected_tag_ids if tag_id not in available_tag_ids]
        if invalid_tag_ids:
            raise web.HTTPBadRequest(text="Unknown forum tags: " + ", ".join(invalid_tag_ids))
        if tag_catalog.requires_tag and not selected_tag_ids:
            raise web.HTTPBadRequest(text="This forum channel requires at least one tag.")
        return selected_tag_ids

    def _avatar_url(self, payload: dict[str, object]) -> str | None:
        avatar = payload.get("avatar")
        user_id = payload.get("id")
        if not avatar or not user_id:
            return None
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar}.png?size=128"

    def _build_bot_invite_url(self, guild_id: int | None = None) -> str:
        params: dict[str, str | int] = {
            "client_id": self._settings.discord_client_id,
            "scope": "bot",
            "permissions": BOT_REQUIRED_PERMISSIONS,
        }
        if guild_id is not None:
            params["guild_id"] = guild_id
            params["disable_guild_select"] = "true"
        return f"https://discord.com/oauth2/authorize?{urlencode(params)}"

    def _render_recent_announcements(
        self,
        *,
        guild_id: int | None,
        recent_announcements: list[AnnouncementRecord],
        title: str = "Recent posts",
    ) -> str:
        if not recent_announcements:
            return f"""
            <div class="recent-posts">
              <h3>{html.escape(title)}</h3>
              <ul><li class="empty-state">No chapters posted yet.</li></ul>
            </div>
            """

        items = "".join(
            f"""
            <li class="recent-post-row">
              <div>
                <strong>{'[TEST] ' if record.is_test else ''}{html.escape(record.manga_title)}</strong><br />
                <span class="muted">{html.escape(record.chapter_title)}</span><br />
                <a href="{html.escape(record.chapter_url)}" target="_blank" rel="noreferrer">Open chapter</a>
                {self._render_thread_link(guild_id=record.guild_id if guild_id is None else guild_id, thread_id=record.thread_id)}
              </div>
              <div class="recent-post-meta">
                <strong>{html.escape(record.short_name)}</strong><br />
                <span class="muted">{html.escape(self._format_relative_timestamp(record.created_at))}</span>
              </div>
            </li>
            """
            for record in recent_announcements[:5]
        )
        return f"""
        <div class="recent-posts">
          <h3>{html.escape(title)}</h3>
          <ul>{items}</ul>
        </div>
        """

    def _render_thread_link(self, *, guild_id: int, thread_id: int | None) -> str:
        if thread_id is None:
            return ""
        return (
            '<br /><a href="'
            + html.escape(f"https://discord.com/channels/{guild_id}/{thread_id}")
            + '" target="_blank" rel="noreferrer">Open thread</a>'
        )

    def _render_status_page(
        self,
        *,
        runtime_status: BotRuntimeStatus,
        recent_announcements: list[AnnouncementRecord],
    ) -> str:
        health_level = self._compute_health_level(runtime_status)
        recent_posts_html = self._render_recent_announcements(
            guild_id=None,
            recent_announcements=recent_announcements,
            title="Recent posts across all servers",
        )
        return f"""
        <section class="panel">
          <div class="guild-header">
            <div>
              <h1>Mangabot Status</h1>
              <p class="muted">Runtime health, polling state, and the latest published chapters.</p>
            </div>
            <div class="guild-actions">
              <a class="button secondary" href="/health">Health JSON</a>
              <a class="button secondary" href="/">Control panel</a>
            </div>
          </div>
          <div class="status-grid">
            <div class="setup-card">
              <strong class="status-{html.escape(health_level)}">{html.escape(health_level.upper())}</strong><br />
              <span class="muted">Overall health</span>
            </div>
            <div class="setup-card">
              <strong>{runtime_status.connected_guild_count}</strong><br />
              <span class="muted">Connected guilds</span>
            </div>
            <div class="setup-card">
              <strong>{runtime_status.configured_guild_count}</strong><br />
              <span class="muted">Configured guilds</span>
            </div>
            <div class="setup-card">
              <strong>{html.escape(self._format_relative_timestamp(runtime_status.last_announcement_at))}</strong><br />
              <span class="muted">Last announcement</span>
            </div>
          </div>
        </section>
        <section class="panel">
          <h2>Runtime</h2>
          <ul class="status-list">
            <li>Started: {html.escape(self._format_absolute_timestamp(runtime_status.started_at))}</li>
            <li>Ready: {html.escape("yes" if runtime_status.ready else "no")}</li>
            <li>Poll running: {html.escape("yes" if runtime_status.poll_in_progress else "no")}</li>
            <li>Last poll started: {html.escape(self._format_absolute_timestamp(runtime_status.last_poll_started_at))}</li>
            <li>Last poll finished: {html.escape(self._format_absolute_timestamp(runtime_status.last_poll_finished_at))}</li>
            <li>Last successful poll: {html.escape(self._format_absolute_timestamp(runtime_status.last_successful_poll_at))}</li>
            <li>Last poll error: {html.escape(runtime_status.last_poll_error or "none")}</li>
          </ul>
        </section>
        {recent_posts_html}
        """

    def _group_announcements_by_guild(
        self,
        announcements: list[AnnouncementRecord],
    ) -> dict[int, list[AnnouncementRecord]]:
        grouped: dict[int, list[AnnouncementRecord]] = {}
        for record in announcements:
            if record.guild_id is None:
                continue
            grouped.setdefault(record.guild_id, []).append(record)
        return grouped

    def _runtime_status_payload(self, runtime_status: BotRuntimeStatus) -> dict[str, object]:
        return {
            "started_at": runtime_status.started_at,
            "ready": runtime_status.ready,
            "configured_guild_count": runtime_status.configured_guild_count,
            "connected_guild_count": runtime_status.connected_guild_count,
            "poll_in_progress": runtime_status.poll_in_progress,
            "last_poll_started_at": runtime_status.last_poll_started_at,
            "last_poll_finished_at": runtime_status.last_poll_finished_at,
            "last_successful_poll_at": runtime_status.last_successful_poll_at,
            "last_poll_error": runtime_status.last_poll_error,
            "last_announcement_at": runtime_status.last_announcement_at,
        }

    def _announcement_payload(self, record: AnnouncementRecord) -> dict[str, object]:
        return {
            "id": record.id,
            "scope_key": record.scope_key,
            "guild_id": record.guild_id,
            "short_name": record.short_name,
            "manga_title": record.manga_title,
            "chapter_title": record.chapter_title,
            "chapter_url": record.chapter_url,
            "thread_id": record.thread_id,
            "is_test": record.is_test,
            "created_at": record.created_at,
        }

    def _compute_health_level(self, runtime_status: BotRuntimeStatus) -> str:
        if runtime_status.last_poll_error:
            return "degraded"
        if not runtime_status.ready:
            return "degraded"
        if runtime_status.configured_guild_count > 0 and runtime_status.connected_guild_count == 0:
            return "degraded"
        return "ok"

    def _format_relative_timestamp(self, timestamp: str | None) -> str:
        if not timestamp:
            return "never"
        try:
            moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return timestamp
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        now = datetime.now(UTC)
        delta_seconds = int((now - moment).total_seconds())
        if delta_seconds < 60:
            return "just now"
        if delta_seconds < 3600:
            return f"{delta_seconds // 60} min ago"
        if delta_seconds < 86400:
            return f"{delta_seconds // 3600} h ago"
        return f"{delta_seconds // 86400} d ago"

    def _format_absolute_timestamp(self, timestamp: str | None) -> str:
        if not timestamp:
            return "never"
        return timestamp.replace("T", " ").replace("+00:00", " UTC")
