# Mangabot

Discord bot that watches configured Mangapill series pages and creates a new thread in a Discord forum channel whenever it detects a new chapter.

## Configuration

Environment variables:

- `DISCORD_BOT_TOKEN`: Discord bot token.
- `DISCORD_FORUM_CHANNEL_ID`: Forum channel ID where posts should be created.
- `MANGA_CONFIG_PATH`: Path to the YAML file with configured manga. Defaults to `mangas.yaml`.
- `STATE_PATH`: JSON file used to persist the last announced chapter per manga. Defaults to `.mangabot-state.json`.
- `POLL_INTERVAL_SECONDS`: How often Mangapill is checked. Defaults to `300`.
- `REQUEST_TIMEOUT_SECONDS`: HTTP timeout for Mangapill requests. Defaults to `20`.

YAML format:

```yaml
mangas:
  - short_name: one-piece
    url: https://mangapill.com/manga/2/one-piece
```

## Run

Install dependencies, create your config files, and start the bot:

```bash
cp .env.example .env
cp mangas.example.yaml mangas.yaml
uv sync
set -a
source .env
set +a
uv run mangabot
```

## Docker

The image uses a multi-stage build: a builder stage creates a wheel, and a small Alpine runtime stage installs only that wheel.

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

- [`compose.yaml`](/Users/lj/PycharmProjects/mangabot/compose.yaml) uses the published image `kryptikker/mangabot:latest`, loads `.env`, mounts `mangas.yaml` read-only at `/config/mangas.yaml`, and persists bot state in `./data`.
- The bot state file is written into `./data/.mangabot-state.json` on the host so container restarts do not lose the last seen chapter.
- If you change the forum channel ID or token, update `.env` and restart the container.

If you want to run it without Compose, you can pull and run the published image manually:

```bash
docker pull kryptikker/mangabot:latest
docker run --rm \
  --env-file .env \
  -e MANGA_CONFIG_PATH=/config/mangas.yaml \
  -e STATE_PATH=/data/.mangabot-state.json \
  -v "$(pwd)/mangas.yaml:/config/mangas.yaml:ro" \
  -v "$(pwd)/data:/data" \
  kryptikker/mangabot:latest
```

### Publish to Docker Hub with GitHub Actions

The repository includes a GitHub Actions workflow at [`docker-publish.yml`](/Users/lj/PycharmProjects/mangabot/.github/workflows/docker-publish.yml) that builds and pushes the image to Docker Hub on pushes to `main`, version tags like `v1.2.3`, or manual runs.

Configure these repository settings in GitHub before using it:

- Repository variable `DOCKERHUB_REPOSITORY`, for example `ljunker/mangabot`
- Repository secret `DOCKERHUB_USERNAME`
- Repository secret `DOCKERHUB_TOKEN`

The workflow publishes multi-architecture images for `linux/amd64` and `linux/arm64`. On the default branch it pushes `latest` and a commit SHA tag; on version tags it also pushes the Git tag and semver tags.

## Behavior

- On first startup, the bot records the latest visible chapter for each series and does not announce it. This avoids posting a backlog.
- On later polls, every newly detected chapter gets its own new forum thread.
- If the bot loses state and the previously seen chapter is no longer present on the page, it only posts the latest chapter to avoid flooding the forum.

## Discord setup notes

- The configured channel must be a Discord forum channel.
- The bot needs permission to view the channel and create posts/threads in it.
- If your forum requires tags on every post, you will need to either disable that requirement or extend the bot to apply tags.
