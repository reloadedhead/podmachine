<p align="center">
  <img src="docs/icon.svg" alt="podmachine icon" width="160" height="160">
</p>

<h1 align="center">podmachine</h1>

Follows YouTube channels, downloads new uploads as audio, tags them, and serves
a podcast RSS feed per channel to any podcast app on your local network.

Runs as a single Docker container, intended for a Raspberry Pi.

## Setup

1. Get the compose file and config:

   ```bash
   mkdir podmachine && cd podmachine
   curl -fsSL -o docker-compose.yml https://raw.githubusercontent.com/reloadedhead/podmachine/main/docker-compose.yml
   mkdir -p config
   curl -fsSL -o config/config.yaml https://raw.githubusercontent.com/reloadedhead/podmachine/main/config/config.example.yaml
   ```

2. Edit `config/config.yaml`: set `base_url` to an address your podcast
   apps can reach on your LAN (e.g. `http://podmachine.local:8000` or
   `http://<pi-ip>:8000`), and list the channels you want to follow. This
   `channels:` list is only a one-time bootstrap — the first time podmachine
   starts with an empty channel database, it imports this list and then
   ignores it from then on. After that, add/remove channels from the admin
   UI (see below) instead of editing config.yaml and restarting.

3. Pull and run:

   ```bash
   docker compose pull
   docker compose up -d
   ```

That's it — podmachine polls and downloads automatically from here on
(`poll_interval_minutes`, starting immediately). Point a podcast app at:

```
http://<pi-ip-or-podmachine.local>:8000/feeds/<channel-slug>.xml
```

To update later, re-run step 3.

## Published image

Every push to `main` that touches `src/`, `Dockerfile`, or
`requirements.txt` builds and publishes a multi-arch (amd64 + arm64)
image via GitHub Actions to `ghcr.io/reloadedhead/podmachine:latest`
(`.github/workflows/docker-publish.yml`) — public, no login needed to
pull.

## Config reference

| Field | Description |
|---|---|
| `poll_interval_minutes` | How often to check channels for new uploads |
| `base_url` | LAN-reachable base URL used in generated feed/enclosure links |
| `channels[].id` | YouTube channel ID (`UC...`) — bootstrap only, see above |
| `channels[].name` | Display name used as podcast/episode metadata — bootstrap only |
| `channels[].slug` | URL-safe identifier, used in feed and file paths — bootstrap only |
| `channels[].category` | Required. One of Apple's fixed iTunes/Apple Podcasts categories — bootstrap only for the initial import; editable afterwards from the channel's admin page |
| `retention.strategy` | `none` (default) or `count` — bootstrap only, see above. See "Episode retention" below |
| `retention.keep_latest` | Episodes to keep per channel when `strategy: count` — bootstrap only |
| `channels[].retention` | Optional per-channel override, set from a channel's admin page — replaces the global retention policy entirely for that channel, not merged |
| `admin.password` | Optional. Set to enable the admin web UI at `/admin/`. It's the PIN the login page asks for (any string; there are no users). Unset disables `/admin/` entirely (404) |

## Endpoints

| Endpoint | Description |
|---|---|
| `GET /healthz` | Liveness check |
| `GET /channels` | Per-channel status: baseline state, poll failures, video counts |
| `POST /run` | Force a full poll + download cycle immediately |
| `POST /poll` | Poll for new videos only, without downloading |
| `POST /process` | Download/tag anything already pending, without polling |
| `GET /feeds/<slug>.xml` | Podcast RSS feed for a channel |
| `GET /media/<slug>/<file>` | Episode audio file |
| `GET /artwork/<slug>.jpg` | Channel cover art |
| `GET /admin/` | Admin dashboard (channel status, episode list, manual poll/process) — only if `admin.password` is set |
| `GET /admin/settings` | Admin settings page (default retention policy, API tokens) — only if `admin.password` is set |
| `POST /mcp` | MCP server (Streamable HTTP) for Claude and other MCP clients — requires an API token, see [MCP server](#mcp-server) |

## Admin web UI

Set `admin.password` in `config.yaml` to enable a small dashboard at
`/admin/` — per-channel status (last poll, failures, backoff, episode
counts), a per-channel episode list with any error messages, and buttons
to trigger a poll or a download/tag pass by hand. From the dashboard you
can also add a channel (a channel URL, @handle or `UC…` ID, plus a required iTunes
category picked from Apple's fixed list — display name and slug are
fetched/generated automatically, or you can set them by hand) and remove
one;
from a channel's detail page you can retry a failed episode, delete an
episode (removes the file, keeps the tombstoned row so it isn't
re-downloaded), change its iTunes category, and override its retention
policy. The Settings page has
a "Default retention" setting — the app-wide policy every channel falls
back to unless it has its own override. All of this is stored in the
database, not config.yaml — no restart needed. It's server-rendered
HTML with [htmx](https://htmx.org) for the interactive bits (auto-refreshing
tables, in-place button actions) — no JS framework, no build step; htmx
itself is vendored into the image rather than loaded from a CDN. It's
protected by a login page that asks only for a PIN, which is the
`admin.password` value; there are no user accounts. Logging in sets a
signed session cookie (valid 30 days, scoped to `/admin`), and **Log out**
in the header clears it. Changing `admin.password` invalidates every
existing session. After 5 wrong PINs from the same address, further
attempts are refused for 5 minutes. The rest of the API (feeds, media,
JSON endpoints) stays unauthenticated, as it always has, since podcast
apps need to reach it without a login prompt.

<p align="center">
  <img src="docs/screenshots/dashboard.png" alt="Channels dashboard" width="49%">
  <img src="docs/screenshots/channel-detail.png" alt="Channel detail page" width="49%">
</p>

## MCP server

podmachine includes an [MCP](https://modelcontextprotocol.io) server at
`/mcp`, so an MCP client like Claude Code or Claude Desktop can manage the
instance for you: "add this channel under Technology", "what failed to
download this week?", "sync now".

| Tool | What it does |
|---|---|
| `list_channels` | Every tracked channel/playlist: slug, status, episode counts, feed URL |
| `get_channel` | One channel's settings and its most recent episodes |
| `add_channel` | Add a channel URL, @handle, `UC…` ID or playlist, with an Apple Podcasts category |
| `update_channel` | Change a channel's category and/or retention override |
| `remove_channel` | Stop tracking a channel |
| `delete_episode` | Delete an episode's file (tombstoned, like the admin Delete button) |
| `queue_episode` | Download a baseline/skipped/deleted/failed episode, then start a sync |
| `sync_now` / `sync_status` | Start a background poll + download, and check its progress |

It uses the Streamable HTTP transport in stateless JSON mode, on the same
port as everything else. Like the rest of podmachine it's meant for your
LAN or a [Tailscale](https://tailscale.com) tailnet, not the public
internet.

**Authentication.** Every request needs `Authorization: Bearer <token>`.
Create tokens under **Settings → API tokens** in the admin UI (each one is
shown once, only a hash is stored, and you can revoke it there), or from
the command line if you don't run the admin UI:

```bash
docker exec podmachine python -m podmachine.tokens create "Claude Code"
docker exec podmachine python -m podmachine.tokens list
docker exec podmachine python -m podmachine.tokens revoke <id>
```

With no tokens, `/mcp` rejects every request.

**Claude Code:**

```bash
claude mcp add --transport http podmachine http://podmachine.local:8000/mcp \
  --header "Authorization: Bearer pm_…"
```

**Claude Desktop** (`claude_desktop_config.json`; Desktop launches local
servers over stdio, so [`mcp-remote`](https://www.npmjs.com/package/mcp-remote)
bridges to the HTTP endpoint):

```json
{
  "mcpServers": {
    "podmachine": {
      "command": "npx",
      "args": ["mcp-remote", "http://podmachine.local:8000/mcp", "--allow-http",
               "--header", "Authorization:${PODMACHINE_TOKEN}"],
      "env": { "PODMACHINE_TOKEN": "Bearer pm_…" }
    }
  }
}
```

Over Tailscale, use the machine's tailnet name instead
(`http://<pi-name>.<tailnet>.ts.net:8000/mcp`). Claude's web and mobile
custom connectors reach servers from Anthropic's cloud, so they can't see a
LAN or tailnet address; exposing podmachine publicly for them would also
need OAuth, which isn't implemented.

## Episode retention

Off by default — downloaded episodes accumulate forever unless you opt
in. Set the default policy from the admin Settings page's "Default
retention" card (or bootstrap it via config.yaml's `retention:` block, see
above) to keep only the N most recent episodes per channel:

```yaml
retention:
  strategy: count
  keep_latest: 20
```

A channel can override this from its own admin page (replaces
the global one entirely, not merged). Deleting an episode removes the
mp3 and marks it `deleted` in the database — the record itself is kept
permanently so it's never mistaken for a new upload and redownloaded.
`age` (delete anything older than N days) and `size` (cap total storage)
strategies are planned but not built yet; see
[`docs/retention.md`](docs/retention.md) for the full design of all
three, including why deletion works the way it does.

## Development

Run tests inside a container matching the production Python version (the
host machine's Python may be newer than what pinned deps have wheels for):

```bash
docker run --rm -v "$(pwd)":/app -w /app python:3.12-slim-bookworm \
  bash -c "pip install -r requirements-dev.txt && pytest -q"
```

## Resilience & hardening

- **Retry with backoff.** A failed download is retried up to 3 times (2s,
  4s backoff) before being marked `failed`. YouTube 403s are often
  transient — this was verified directly: a manual retry during testing
  succeeded immediately, and the automated retry logs the same recovery
  pattern in production use.
- **Long-range retry.** Some 403s aren't transient within a single cycle
  but do resolve over days, as YouTube's bot-detection rollouts are
  partial and evolving (see
  [`docs/known-issues.md`](docs/known-issues.md)). Anything still `failed`
  gets automatically requeued once a day, capped at 5 attempts, so
  recovery doesn't depend on someone noticing and manually reprocessing.
- **Per-channel circuit breaker.** A channel that fails to poll 5 times in
  a row (bad channel ID, deleted channel, persistent network issue) is left
  alone for 1 hour instead of being retried every cycle. Each feed request
  is itself retried up to 3 times (2s, 4s backoff) on 404/429/5xx and
  connection errors first, since YouTube's RSS endpoint returns transient
  404s for valid channels. The failure count resets on the next successful
  poll, or when a backoff expires. Visible in `/channels` via
  `consecutive_poll_failures`, `backed_off_until`, and `last_poll_error`.
- **Politeness.** Channels are polled sequentially with a randomized 1-4s
  gap between them, not in parallel; downloads use a similar gap plus a
  ~2MB/s rate limit. None of this is about bandwidth — it's about not
  looking like a script hammering YouTube as fast as possible.
- **Non-root, read-only container.** The container runs as an unprivileged
  user (uid 1000) with a read-only root filesystem — only `/data` and
  `/tmp` (tmpfs) are writable. Verified end-to-end under both restrictions:
  real downloads, tagging, and feed/media serving all still work; writing
  anywhere else in the container fails as intended.
- When a channel is added, only its latest video is downloaded (skipping
  Shorts, except in playlists), so the feed has an episode for podcast apps
  that refuse to add an empty one. The rest of its history isn't
  backfilled; after that, only newly published videos are downloaded.
- YouTube Shorts are skipped, detected directly from the RSS entry's link
  (`/shorts/...` vs `/watch?v=...`) — no extra request needed.
- The Docker image bundles Deno as yt-dlp's JS runtime, required for
  YouTube's signature extraction — without it, downloads fail with a
  misleading HTTP 403.
- **Feed artwork.** Each channel's real avatar is fetched once (via a cheap
  yt-dlp metadata-only call that doesn't enumerate any videos), cached to
  `/data/artwork/<slug>.jpg`, and served at `/artwork/<slug>.jpg` for use
  as the podcast's cover art — not hotlinked from Google's CDN. Until it's
  fetched (or if the fetch ever fails), the feed falls back to borrowing
  the most recent episode's thumbnail so it's never imageless. Per-episode
  artwork always uses that episode's own real thumbnail.
- Each channel has its own iTunes category, required when it's added and
  changeable afterwards from the channel's admin page. It's constrained to
  Apple's fixed top-level category list (both in the Pydantic model and via
  a SQL `CHECK` constraint on the `channels` table) since Apple rejects
  anything else; subcategories aren't supported yet.
- For personal/private LAN use only — don't expose this outside your network
  or redistribute the feeds.

## yt-dlp update runbook

`yt-dlp` is pinned to a specific tested version in `requirements.txt`
because YouTube changes frequently enough that an untested update can
silently break downloads. Signs you need to bump it:

- Downloads that used to work now fail consistently (not just an
  occasional 403 that clears on retry — see the retry/backoff logs)
- `/channels` shows a channel's episodes stuck in `failed` across multiple
  cycles

To update:

```bash
# find the latest version
docker run --rm python:3.12-slim-bookworm bash -c \
  "pip install --quiet yt-dlp && python3 -c 'import yt_dlp; print(yt_dlp.version.__version__)'"
```

Edit the `yt-dlp==...` line in `requirements.txt` to that version, then
rebuild (`docker compose up --build -d`) and check `/channels` after the
next cycle. If it doesn't help, it's usually a matter of days before
yt-dlp ships a fix — try again then.
