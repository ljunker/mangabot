# Mangabot

[![Pylint](https://github.com/ljunker/mangabot/actions/workflows/pylint.yml/badge.svg)](https://github.com/ljunker/mangabot/actions/workflows/pylint.yml)
[![Coverage](https://github.com/ljunker/mangabot/actions/workflows/coverage.yml/badge.svg)](https://github.com/ljunker/mangabot/actions/workflows/coverage.yml)
[![Docker Version](https://img.shields.io/docker/v/kryptikker/mangabot?sort=semver&label=docker)](https://hub.docker.com/r/kryptikker/mangabot)

Discord bot that watches configured manga series pages on supported sources like Mangapill and WEBTOON and creates a new thread in a Discord forum channel whenever it detects a new chapter.

One bot instance can be invited to multiple Discord servers. Configuration is stored in SQLite and can be managed through a built-in web control panel with Discord login.

Role-based command access is also supported per server. By default, write commands require `Manage Server` or `Administrator`, but you can grant individual `/manga` commands to specific Discord roles with `/manga add-right`.

## Configuration

Environment variables:

- `DISCORD_BOT_TOKEN`: Discord bot token.
- `DISCORD_CLIENT_ID`: Discord application client ID for the web login.
- `DISCORD_CLIENT_SECRET`: Discord application client secret for the web login.
- `DISCORD_OAUTH_REDIRECT_URI`: Full callback URL for Discord OAuth, for example `http://localhost:8080/oauth/callback`.
- `WEB_SESSION_SECRET`: Secret used to sign login cookies.
- `WEB_HOST`: Bind host for the web server. Defaults to `0.0.0.0`.
- `WEB_PORT`: Bind port for the web server. Defaults to `8080`.
- `DISCORD_FORUM_CHANNEL_ID`: Optional fallback forum channel ID for the legacy single-guild config format.
- `MANGA_CONFIG_PATH`: Optional YAML bootstrap file. If the database is empty on first start, its contents are imported once.
- `DATABASE_PATH`: SQLite database path for guild and manga configuration. Defaults to `data/mangabot.db`.
- `STATE_PATH`: JSON file used to persist the last announced chapter per manga. Defaults to `.mangabot-state.json`.
- `POLL_INTERVAL_SECONDS`: How often Mangapill is checked. Defaults to `300`.
- `REQUEST_TIMEOUT_SECONDS`: HTTP timeout for Mangapill requests. Defaults to `20`.

Optional YAML bootstrap format:

```yaml
guilds:
  - guild_id: 123456789012345678
    forum_channel_id: 234567890123456789
    admin_channel_id: 210987654321098765
    mangas:
      - short_name: one-piece
        url: https://mangapill.com/manga/2/one-piece
        forum_tag_ids:
          - 345678901234567890

  - guild_id: 345678901234567890
    forum_channel_id: 456789012345678901
    mangas:
      - short_name: dungeon-crawler-carl
        url: https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177
```

The legacy single-guild format with a top-level `mangas:` list still works if `DISCORD_FORUM_CHANNEL_ID` is set, but new setups should use `guilds:`. Older YAML files with guild-level `forum_tag_ids` are still accepted as a bootstrap default and get copied onto each manga entry.

Supported source URLs today:

- Mangapill series pages like `https://mangapill.com/manga/2/one-piece`
- WEBTOON series list pages like `https://www.webtoons.com/en/fantasy/dungeon-crawler-carl/list?title_no=8177`

## Run

Install dependencies, set your environment, and start the bot:

```bash
cp .env.example .env
uv sync
set -a
source .env
set +a
uv run mangabot
```

Then open [http://localhost:8080](http://localhost:8080), sign in with Discord, and manage manga subscriptions per server from the browser.

The same web server also exposes:

- `/status` for a human-readable runtime and announcement overview
- `/health` for a small JSON health payload

If you want to preload servers and mangas before the first start, also create `mangas.yaml` from [`mangas.example.yaml`](/Users/lj/PycharmProjects/mangabot/mangas.example.yaml).

Before the web UI works, configure your Discord application:

1. In the Discord developer portal, add `http://localhost:8080/oauth/callback` as an OAuth2 redirect URL for local use.
2. Open the control panel and use the built-in invite links to add the bot to every server you want to manage.
3. Make sure your Discord user has server ownership, `Administrator`, or `Manage Server` permission on those servers.

## Reverse Proxy

If you want to expose the web UI through Nginx, keep Mangabot bound only to localhost and let Nginx handle TLS and authentication.

For Docker Compose, publish the port only on loopback:

```yaml
ports:
  - "127.0.0.1:8080:8080"
```

Example Nginx config with Basic Auth:

```nginx
server {
    listen 8443 ssl;
    listen [::]:8443 ssl;
    server_name mangabot.your.server.de;

    ssl_certificate /etc/letsencrypt/live/your.server.de/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/your.server.de/privkey.pem;

    auth_basic "Mangabot";
    auth_basic_user_file /etc/nginx/.htpasswd-mangabot;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;

        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }
}
```

Create the password file, test Nginx, and reload it:

```bash
sudo apt install apache2-utils
sudo htpasswd -c /etc/nginx/.htpasswd-mangabot your-user
sudo nginx -t
sudo systemctl reload nginx
```

When using a reverse proxy, `DISCORD_OAUTH_REDIRECT_URI` must point to the external callback URL, for example:

```env
DISCORD_OAUTH_REDIRECT_URI=https://mangabot.your.server.de:8443/oauth/callback
```

Add that same URL to the Discord developer portal as an allowed OAuth2 redirect URI.

## Release

Use the release helper to bump the project version, amend the latest commit, and create a git tag in one step:

```bash
./scripts/release_version.py patch
```

It accepts `patch`, `minor`, `major`, or an explicit version like `0.3.0`.

Examples:

```bash
./scripts/release_version.py minor
./scripts/release_version.py 1.0.0
./scripts/release_version.py patch --no-verify
```

By default the script requires a clean git worktree, amends the latest commit message with a `Version bumped to X.Y.Z.` line, and creates tags with a `v` prefix such as `v0.3.0`.

If your local commit hooks reject the amend for unrelated patterns in staged files, use `--no-verify` to skip commit hooks for that amend step.

## Quality Checks

Run the focused unit tests locally with:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

To mirror the GitHub Actions jobs locally after installing the extra tools in your environment:

```bash
PYTHONPATH=src python3 -m pylint src tests
PYTHONPATH=src python3 -m coverage run --source=src/mangabot -m unittest discover -s tests
python3 -m coverage report
```

## Docker

The image uses a multi-stage build: a builder stage creates a wheel, and a small Alpine runtime stage installs only that wheel. The same container runs both the Discord bot and the web control panel.

With Docker Compose:

```bash
mkdir -p data
docker compose up -d
```

Stop it with:

```bash
docker compose down
```

Notes:

- [`compose.yaml`](/Users/lj/PycharmProjects/mangabot/compose.yaml) uses the published image `kryptikker/mangabot:latest`, exposes the web UI on port `8080`, and persists both config and bot state in `./data`.
- The bot state file is written into `./data/.mangabot-state.json` on the host so container restarts do not lose the last seen chapter.
- The SQLite config database is written to `./data/mangabot.db`.
- If you want to bootstrap the database from YAML on the very first start, set `MANGA_CONFIG_PATH` and mount that file into the container yourself.
- A single bot instance can now manage multiple Discord servers from the web UI; `mangas.yaml` is only an optional bootstrap source.

If you want to run it without Compose, you can pull and run the published image manually:

```bash
docker pull kryptikker/mangabot:latest
docker run --rm \
  --env-file .env \
  -p 8080:8080 \
  -e MANGA_CONFIG_PATH=/config/mangas.yaml \
  -e DATABASE_PATH=/data/mangabot.db \
  -e STATE_PATH=/data/.mangabot-state.json \
  -v "$(pwd)/data:/data" \
  kryptikker/mangabot:latest
```

If you want YAML bootstrap in the manual Docker run, add `-v "$(pwd)/mangas.yaml:/config/mangas.yaml:ro"`.

## Web Interface

The web UI lets you:

- sign in with Discord OAuth
- invite the bot to a new server from the setup panel or from an individual server card
- see the servers you are allowed to manage
- set the forum channel ID per server
- set an optional admin text channel per server for operational error messages
- choose forum tags per manga from a multi-select in the server card
- send a test post to verify the forum channel setup
- add and remove manga subscriptions per server
- see the most recently posted chapters per server
- open a dedicated status page with bot health, last poll times, and recent posts across all servers

The control panel only shows servers where your Discord user is the owner or has `Administrator` / `Manage Server`. If the bot has not been invited to a server yet, you can still save configuration, but announcements will not work until the bot joins that guild.

## Slash Commands

The bot also syncs server-local slash commands under `/manga`:

- `/manga list`
- `/manga set-channel`
- `/manga set-admin`
- `/manga add-tag`
- `/manga remove-tag`
- `/manga add`
- `/manga remove`
- `/manga test`

`/manga list` can be used by everyone in the server. The other `/manga` commands require `Manage Server` or `Administrator`.

### Publish to Docker Hub with GitHub Actions

The repository includes two GitHub Actions workflows:

- [`docker-publish-latest.yml`](/Users/lj/PycharmProjects/mangabot/.github/workflows/docker-publish-latest.yml) builds and pushes only `latest` on pushes to `main`
- [`docker-publish-version.yml`](/Users/lj/PycharmProjects/mangabot/.github/workflows/docker-publish-version.yml) builds and pushes only version tags on Git tags like `v1.2.3`

Configure these repository settings in GitHub before using it:

- Repository variable `DOCKERHUB_REPOSITORY`, for example `kryptikker/mangabot`
- Repository secret `DOCKERHUB_USERNAME`
- Repository secret `DOCKERHUB_TOKEN`

Both workflows publish multi-architecture images for `linux/amd64` and `linux/arm64`. The `main` workflow only pushes `latest`. The tag workflow pushes the Git tag and semver tags like `1.2.3` and `1.2`.

Additional CI workflows:

- [`pylint.yml`](/Users/lj/PycharmProjects/mangabot/.github/workflows/pylint.yml) runs Pylint on `src` and `tests`
- [`coverage.yml`](/Users/lj/PycharmProjects/mangabot/.github/workflows/coverage.yml) runs the unit tests with `coverage.py` and uploads `coverage.xml`

## Behavior

- On first startup for a given server and manga, the bot records the latest visible chapter and does not announce it. This avoids posting a backlog.
- On later polls, every newly detected chapter gets its own new forum thread.
- If the bot loses state and the previously seen chapter is no longer present on the page, it only posts the latest chapter to avoid flooding the forum.

## Discord setup notes

- Each configured `forum_channel_id` must point to a Discord forum channel in the matching guild.
- Optional `admin_channel_id` points to a normal Discord text channel where Mangabot can post operational errors.
- Optional `forum_tag_ids` are stored per manga and applied to that manga's announcement threads.
- The bot needs permission to view the channel and create posts/threads in every configured server.
- If you configure an admin channel, the bot also needs permission to send messages there.
- Invite the same bot to multiple Discord servers if you want one running instance to publish to all of them.
- If your forum requires tags on every post, configure them per manga in the web UI or with `/manga add-tag`.
