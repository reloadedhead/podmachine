"""MCP server: lets an MCP client (Claude Code, Claude Desktop, …) manage
this podmachine instance — list/add/remove channels, change their settings,
requeue or delete episodes, and kick off a sync.

Served over Streamable HTTP at /mcp, inside the same FastAPI app, in
stateless JSON mode (every request stands alone; no session state to lose
on restart). Every request needs ``Authorization: Bearer <token>`` with a
token from podmachine.tokens — see require_token below.

It's meant for a trusted network (LAN or a tailnet), like the rest of
podmachine; the bearer token is what keeps other devices on that network
from driving it.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import ValidationError
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from podmachine.channel_service import add_channel_from_source
from podmachine.channels import (
    delete_channel,
    get_channel,
    list_channels,
    update_channel_category,
    update_channel_retention,
)
from podmachine.config import ITUNES_CATEGORIES, RetentionConfig
from podmachine.db import connect
from podmachine.processor import retry_video
from podmachine.queries import channel_status_rows, channel_videos
from podmachine.retention import delete_episode as db_delete_episode
from podmachine.settings import get_default_retention
from podmachine.tokens import verify_token

Category = Literal[*ITUNES_CATEGORIES]

# Episodes that queue_episode can (re)queue: never downloaded, deleted, or
# failed. Same set as the admin UI's Queue + Retry buttons combined.
REQUEUEABLE_STATUSES = {"baseline", "skipped_short", "deleted", "failed"}

INSTRUCTIONS = """\
podmachine turns YouTube channels and playlists into podcast feeds.
Each tracked source is identified by its slug. New channels start by
recording a baseline: of the existing videos only the latest is downloaded;
after that, only newly published ones are downloaded automatically. Use queue_episode to
download an older one on purpose."""


def _sync_summary(snapshot: dict) -> dict:
    keys = (
        "phase", "running", "percent", "current", "downloaded", "failed_downloads",
        "poll_errors", "fatal_error", "finished_at", "summary_title", "summary_detail",
    )
    return {k: snapshot[k] for k in keys}


def create_mcp_server(state: Any) -> MCPServer:
    """Build the server. `state` is the FastAPI app.state (config, db_path,
    sync), read at call time so it can be filled in by the app's lifespan."""
    mcp = MCPServer(name="podmachine", instructions=INSTRUCTIONS)

    def db() -> sqlite3.Connection:
        return connect(state.db_path)

    def feed_url(slug: str) -> str:
        return f"{state.config.base_url}/feeds/{slug}.xml"

    def find_channel(conn: sqlite3.Connection, slug: str):
        channel = get_channel(conn, slug)
        if channel is None:
            raise ToolError(f"No channel with slug {slug!r}. Use list_channels to see the slugs.")
        return channel

    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    # Python names end in _tool where the tool name would shadow an import.
    @mcp.tool(name="list_channels", annotations=read_only)
    def list_channels_tool() -> dict:
        """List every tracked channel/playlist with its slug, status (last
        poll, failures, backoff) and episode counts by status."""
        conn = db()
        try:
            channels = list_channels(conn)
            rows = channel_status_rows(conn, channels)
        finally:
            conn.close()
        categories = {c.slug: c.category for c in channels}
        for row in rows:
            row["category"] = categories[row["slug"]]
            row["feed_url"] = feed_url(row["slug"])
            row.pop("has_avatar", None)
            row.pop("is_playlist", None)
        return {"channels": rows}

    @mcp.tool(name="get_channel", annotations=read_only)
    def get_channel_tool(slug: str, limit: int = 25) -> dict:
        """One channel's settings (category, retention override and the
        default it falls back to), feed URL, and its most recently
        discovered episodes (newest first, up to `limit`)."""
        conn = db()
        try:
            channel = find_channel(conn, slug)
            videos = [dict(row) for row in channel_videos(conn, slug, limit=max(1, min(limit, 200)))]
            default_retention = get_default_retention(conn)
        finally:
            conn.close()
        return {
            "slug": channel.slug,
            "name": channel.name,
            "id": channel.id,
            "source_type": channel.source_type,
            "category": channel.category,
            "retention": channel.retention.model_dump() if channel.retention else None,
            "default_retention": default_retention.model_dump(),
            "feed_url": feed_url(channel.slug),
            "episodes": videos,
        }

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False, open_world_hint=True))
    def add_channel(source: str, category: Category, name: str = "", slug: str = "") -> dict:
        """Start tracking a YouTube channel or playlist.

        `source` can be a channel URL (youtube.com/@handle, /channel/UC…,
        /c/…, /user/…), a bare @handle, a UC… channel ID, or a playlist URL
        or ID. `category` is the Apple Podcasts category for the feed.
        `name` and `slug` are optional: the name is fetched from YouTube and
        the slug generated from it when left blank.
        """
        conn = db()
        try:
            try:
                channel = add_channel_from_source(conn, source, category, name=name, slug=slug)
            except (ValidationError, ValueError) as exc:
                raise ToolError(str(exc)) from exc
        finally:
            conn.close()
        return {
            "slug": channel.slug,
            "name": channel.name,
            "id": channel.id,
            "source_type": channel.source_type,
            "category": channel.category,
            "feed_url": feed_url(channel.slug),
            "note": "Added. The next poll downloads the latest video and records the rest as a baseline; after that, only new videos are downloaded.",
        }

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True, open_world_hint=False))
    def update_channel(
        slug: str,
        category: Category | None = None,
        retention: Literal["default", "none", "count"] | None = None,
        keep_latest: int | None = None,
    ) -> dict:
        """Change a channel's category and/or retention. Omitted fields stay
        as they are. `retention`: "default" removes the channel's override
        (it then follows the app-wide default), "none" keeps every episode,
        "count" keeps the `keep_latest` most recent and deletes older files."""
        conn = db()
        try:
            find_channel(conn, slug)
            new_retention: RetentionConfig | None = None
            if retention not in (None, "default"):
                try:
                    new_retention = RetentionConfig(strategy=retention, keep_latest=keep_latest)
                except ValidationError as exc:
                    raise ToolError(str(exc)) from exc
            if category is not None:
                update_channel_category(conn, slug, category)
            if retention is not None:
                update_channel_retention(conn, slug, new_retention)
            channel = find_channel(conn, slug)
        finally:
            conn.close()
        return {
            "slug": channel.slug,
            "category": channel.category,
            "retention": channel.retention.model_dump() if channel.retention else None,
        }

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True, open_world_hint=False))
    def remove_channel(slug: str) -> dict:
        """Stop tracking a channel and remove it from podmachine. Its feed
        stops working. Confirm with the user before calling this."""
        conn = db()
        try:
            channel = find_channel(conn, slug)
            delete_channel(conn, slug)
        finally:
            conn.close()
        return {"removed": channel.slug, "name": channel.name}

    def find_video(conn: sqlite3.Connection, slug: str, video_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT video_id, title, status, file_path FROM videos WHERE video_id = ? AND channel_slug = ?",
            (video_id, slug),
        ).fetchone()
        if row is None:
            raise ToolError(f"No episode {video_id!r} in channel {slug!r}. Use get_channel to list them.")
        return row

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True, open_world_hint=False))
    def delete_episode(slug: str, video_id: str) -> dict:
        """Delete an episode's audio file. It's kept as a tombstone so it
        isn't downloaded again; queue_episode brings it back."""
        conn = db()
        try:
            row = find_video(conn, slug, video_id)
            db_delete_episode(conn, video_id, row["file_path"])
        finally:
            conn.close()
        return {"deleted": video_id, "title": row["title"]}

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True, open_world_hint=True))
    def queue_episode(slug: str, video_id: str) -> dict:
        """Download an episode that wasn't downloaded automatically (from
        the baseline, skipped as a Short, deleted, or failed). Marks it
        pending and starts a background sync; check sync_status for
        progress."""
        conn = db()
        try:
            row = find_video(conn, slug, video_id)
            if row["status"] not in REQUEUEABLE_STATUSES:
                raise ToolError(f"Episode is {row['status']!r}; only {sorted(REQUEUEABLE_STATUSES)} can be queued")
            retry_video(conn, video_id)
        finally:
            conn.close()
        started = state.sync.start(state.config, state.db_path)
        return {
            "queued": video_id,
            "title": row["title"],
            "sync_started": started,
            "note": None if started else "A sync was already running; the episode will be picked up next cycle.",
        }

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=True, open_world_hint=True))
    def sync_now() -> dict:
        """Poll every channel for new videos and download whatever is
        pending, in the background. Returns right away; check sync_status
        for progress. Does nothing if a sync is already running."""
        started = state.sync.start(state.config, state.db_path)
        return {"started": started, **_sync_summary(state.sync.snapshot())}

    @mcp.tool(annotations=read_only)
    def sync_status() -> dict:
        """Progress of the current manual sync, or the summary of the last
        one (kept for a few minutes after it finishes)."""
        return _sync_summary(state.sync.snapshot())

    return mcp


def build_session_manager(mcp: MCPServer):
    # Host/Origin (DNS-rebinding) checks are off: podmachine is reached by
    # whatever LAN or tailnet name you give it, and the bearer token already
    # stops a browser on another origin from driving it.
    mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return mcp.session_manager


class MCPEndpoint:
    """ASGI endpoint for /mcp: checks the bearer token, then hands the
    request to the session manager the app's lifespan started. A class
    rather than a function because Starlette's Route treats a plain function
    as a request -> response handler, not a raw ASGI app."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await _handle_mcp(scope, receive, send)


async def _handle_mcp(scope: Scope, receive: Receive, send: Send) -> None:
    app = scope["app"]
    headers = dict(scope.get("headers") or [])
    auth = headers.get(b"authorization", b"").decode("latin-1")
    scheme, _, token = auth.partition(" ")
    authorized = False
    if scheme.lower() == "bearer" and token.strip():
        conn = connect(app.state.db_path)
        try:
            authorized = verify_token(conn, token.strip())
        finally:
            conn.close()
    if not authorized:
        response = JSONResponse(
            {"error": "invalid_token", "error_description": "Send Authorization: Bearer <podmachine API token>"},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="podmachine"'},
        )
        await response(scope, receive, send)
        return
    await app.state.mcp_session_manager.handle_request(scope, receive, send)


mcp_endpoint = MCPEndpoint()
