from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from podmachine.config import ITUNES_CATEGORIES

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_state (
    slug TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    baseline_established INTEGER NOT NULL DEFAULT 0,
    last_polled_at TEXT
);

CREATE TABLE IF NOT EXISTS videos (
    video_id TEXT PRIMARY KEY,
    channel_slug TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT NOT NULL,
    status TEXT NOT NULL,
    discovered_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_videos_channel_slug ON videos(channel_slug);

-- Source of truth for which channels are tracked, once bootstrapped (see
-- podmachine.channels.import_channels_from_config_if_empty). config.yaml's
-- `channels` list only seeds this table the first time it's empty; after
-- that, edits go through the admin UI and land here, not in config.yaml.
CREATE TABLE IF NOT EXISTS channels (
    slug TEXT PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    retention_json TEXT
);

-- Small key/value store for app-wide settings managed from the admin UI
-- (currently just the default retention policy) rather than config.yaml,
-- same bootstrap-once-then-DB-is-source-of-truth pattern as `channels`.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Bearer tokens for the MCP endpoint (/mcp). Only a SHA-256 hash of each
-- token is stored; the plaintext is shown once, when it's created. See
-- podmachine.tokens.
CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    prefix TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
"""

# Additive columns layered onto `videos` after the initial release. Applied
# via ALTER TABLE rather than baked into SCHEMA so existing deployments keep
# their data instead of needing the volume wiped on every schema change.
VIDEO_COLUMNS = {
    "file_path": "TEXT",
    "file_size": "INTEGER",
    "downloaded_at": "TEXT",
    "error_message": "TEXT",
    "description": "TEXT",
    "thumbnail_url": "TEXT",
    "duration_seconds": "INTEGER",
    "deleted_at": "TEXT",
    "last_attempt_at": "TEXT",
    "long_range_retry_count": "INTEGER NOT NULL DEFAULT 0",
}

CHANNEL_STATE_COLUMNS = {
    "consecutive_poll_failures": "INTEGER NOT NULL DEFAULT 0",
    "backed_off_until": "TEXT",
    "last_poll_error": "TEXT",
    "avatar_path": "TEXT",
}

# SQLite has no native ENUM type; a CHECK constraint against the same list
# ChannelConfig.category validates against (config.ITUNES_CATEGORIES) is the
# closest equivalent. Pre-existing channels (added before this column
# existed) backfill to the DEFAULT rather than being left with no category.
_CATEGORY_ENUM_SQL = ", ".join("'" + c.replace("'", "''") + "'" for c in ITUNES_CATEGORIES)
CHANNEL_COLUMNS = {
    "category": (
        "TEXT NOT NULL DEFAULT 'Society & Culture' "
        f"CHECK (category IN ({_CATEGORY_ENUM_SQL}))"
    ),
    # 'channel': `id` is a UC… channel ID polled via RSS. 'playlist': `id` is
    # a playlist ID polled via yt-dlp (see youtube.fetch_playlist_entries).
    "source_type": "TEXT NOT NULL DEFAULT 'channel' CHECK (source_type IN ('channel', 'playlist'))",
}


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _ensure_columns(conn, "videos", VIDEO_COLUMNS)
        _ensure_columns(conn, "channel_state", CHANNEL_STATE_COLUMNS)
        _ensure_columns(conn, "channels", CHANNEL_COLUMNS)
        conn.commit()
    finally:
        conn.close()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, col_type in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
