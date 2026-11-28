from __future__ import annotations

import pytest

import podmachine.config
from podmachine.db import connect, init_db
from podmachine.tokens import create_token, list_tokens, main, revoke_token, verify_token


@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "db.sqlite3"
    init_db(db_path)
    c = connect(db_path)
    yield c
    c.close()


def test_created_token_verifies_and_only_its_hash_is_stored(conn):
    token = create_token(conn, "Claude Code")
    assert token.startswith("pm_") and len(token) > 40
    assert verify_token(conn, token)
    stored = conn.execute("SELECT * FROM api_tokens").fetchone()
    assert token not in tuple(stored)
    assert stored["prefix"] == token[:9]


def test_verify_records_last_used(conn):
    token = create_token(conn, "x")
    assert list_tokens(conn)[0]["last_used_at"] is None
    verify_token(conn, token)
    assert list_tokens(conn)[0]["last_used_at"] is not None


def test_wrong_or_malformed_tokens_rejected(conn):
    token = create_token(conn, "x")
    assert not verify_token(conn, token + "x")
    assert not verify_token(conn, "")
    assert not verify_token(conn, "not-a-pm-token")


def test_revoked_token_stops_working(conn):
    token = create_token(conn, "x")
    token_id = list_tokens(conn)[0]["id"]
    assert revoke_token(conn, token_id)
    assert not verify_token(conn, token)
    assert not revoke_token(conn, token_id)


def test_token_needs_a_name(conn):
    with pytest.raises(ValueError):
        create_token(conn, "   ")


def test_cli_create_list_revoke(tmp_path, monkeypatch, capsys):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(f"base_url: http://podmachine.local:8000\ndata_dir: {tmp_path}\n")
    monkeypatch.setattr(podmachine.config, "DEFAULT_CONFIG_PATH", config_path)

    assert main(["create", "laptop"]) == 0
    token = capsys.readouterr().out.strip()
    assert token.startswith("pm_")

    assert main(["list"]) == 0
    listing = capsys.readouterr().out
    assert "laptop" in listing and token[:9] in listing and token not in listing

    assert main(["revoke", "1"]) == 0
    assert main(["revoke", "1"]) == 1
