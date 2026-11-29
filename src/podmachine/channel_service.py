"""Adding a channel from whatever the user typed (URL, @handle, UC… ID or
playlist), shared by the admin "Add channel" form and the MCP add_channel
tool so the two resolve input the same way."""
from __future__ import annotations

import sqlite3

import requests
import yt_dlp

from podmachine.channels import add_channel, slugify, unique_slug
from podmachine.config import ChannelConfig
from podmachine.youtube import fetch_channel_name, fetch_playlist_name, resolve_source


def add_channel_from_source(
    conn: sqlite3.Connection,
    source: str,
    category: str,
    name: str = "",
    slug: str = "",
) -> ChannelConfig:
    """Resolve `source`, fill in a display name (fetched from YouTube unless
    given) and a unique slug (generated from the name unless given), and
    store the channel.

    Raises ValueError (bad input, unresolvable handle, name fetch failed),
    DuplicateChannelError (a ValueError) or pydantic's ValidationError (bad
    category) — all safe to show to the user as-is.
    """
    source_type, youtube_id = resolve_source(source)
    resolved_name = name.strip()
    if not resolved_name:
        try:
            if source_type == "playlist":
                resolved_name = fetch_playlist_name(youtube_id)
            else:
                resolved_name = fetch_channel_name(youtube_id)
        except (requests.RequestException, yt_dlp.utils.DownloadError):
            resolved_name = None
        if not resolved_name:
            raise ValueError(f"Couldn't fetch a {source_type} name for {youtube_id!r} — enter one manually")

    channel = ChannelConfig(
        id=youtube_id,
        name=resolved_name,
        slug=slug.strip() or unique_slug(conn, slugify(resolved_name)),
        category=category,
        source_type=source_type,
    )
    add_channel(conn, channel)
    return channel
