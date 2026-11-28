"""API tokens for the MCP endpoint.

Tokens are random, high-entropy strings (``pm_`` + 32 bytes urlsafe), so a
plain SHA-256 is enough to store them — no slow password hash needed. Only
the hash and a short display prefix are kept; the full token is returned
once, from create_token, and can't be recovered afterwards.

Also usable from the command line, for instances without an admin password:

    python -m podmachine.tokens create "Claude Code"
    python -m podmachine.tokens list
    python -m podmachine.tokens revoke <id>
"""
from __future__ import annotations

import argparse
import hashlib
import secrets
import sqlite3
import sys

from podmachine.db import connect, init_db, utcnow_iso

TOKEN_PREFIX = "pm_"
# Shown in the token list so you can tell tokens apart: "pm_" + 6 chars.
DISPLAY_PREFIX_LEN = len(TOKEN_PREFIX) + 6


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_token(conn: sqlite3.Connection, name: str) -> str:
    name = name.strip()
    if not name:
        raise ValueError("Give the token a name, e.g. the client that will use it")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO api_tokens (name, token_hash, prefix, created_at) VALUES (?, ?, ?, ?)",
        (name, _hash(token), token[:DISPLAY_PREFIX_LEN], utcnow_iso()),
    )
    conn.commit()
    return token


def list_tokens(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, name, prefix, created_at, last_used_at FROM api_tokens ORDER BY created_at DESC, id DESC"
    ).fetchall()


def revoke_token(conn: sqlite3.Connection, token_id: int) -> bool:
    cursor = conn.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,))
    conn.commit()
    return cursor.rowcount > 0


def verify_token(conn: sqlite3.Connection, token: str) -> bool:
    """True if `token` is a live token, recording when it was last used.
    The lookup is by hash, so there's no plaintext comparison to time."""
    if not token.startswith(TOKEN_PREFIX):
        return False
    cursor = conn.execute(
        "UPDATE api_tokens SET last_used_at = ? WHERE token_hash = ?", (utcnow_iso(), _hash(token))
    )
    conn.commit()
    return cursor.rowcount > 0


def main(argv: list[str] | None = None) -> int:
    from podmachine.config import load_config

    parser = argparse.ArgumentParser(prog="python -m podmachine.tokens", description="Manage MCP API tokens")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="create a token and print it (shown only once)")
    create.add_argument("name")
    sub.add_parser("list", help="list tokens")
    revoke = sub.add_parser("revoke", help="revoke a token by id")
    revoke.add_argument("id", type=int)
    args = parser.parse_args(argv)

    db_path = load_config().data_dir / "podmachine.sqlite3"
    init_db(db_path)
    conn = connect(db_path)
    try:
        if args.command == "create":
            print(create_token(conn, args.name))
        elif args.command == "list":
            for row in list_tokens(conn):
                print(f"{row['id']}\t{row['name']}\t{row['prefix']}…\tcreated {row['created_at']}"
                      f"\tlast used {row['last_used_at'] or 'never'}")
        elif args.command == "revoke":
            if not revoke_token(conn, args.id):
                print(f"No token with id {args.id}", file=sys.stderr)
                return 1
            print(f"Revoked token {args.id}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
