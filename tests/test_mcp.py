from __future__ import annotations

import json
from unittest.mock import MagicMock

import podmachine.config
import podmachine.main
import pytest
from fastapi.testclient import TestClient

from podmachine.db import connect
from podmachine.main import app
from podmachine.tokens import create_token


@pytest.fixture
def client(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"base_url: http://podmachine.local:8000\n"
        f"data_dir: {tmp_path}\n"
        "channels:\n"
        "  - id: UC1\n"
        "    name: Example Channel\n"
        "    slug: example-channel\n"
        "    category: Comedy\n"
    )
    monkeypatch.setattr(podmachine.config, "DEFAULT_CONFIG_PATH", config_path)
    monkeypatch.setattr(podmachine.main, "start_scheduler", lambda config, db_path: MagicMock())
    with TestClient(app) as c:
        yield c


@pytest.fixture
def token(client):
    conn = connect(client.app.state.db_path)
    try:
        return create_token(conn, "test")
    finally:
        conn.close()


HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _rpc(client, token, method, params=None):
    headers = dict(HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers)


def _call(client, token, tool, **arguments):
    response = _rpc(client, token, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    text = result["content"][0]["text"]
    return result["isError"], (text if result["isError"] else json.loads(text))


def _insert_video(client, video_id, status, file_path=None):
    conn = connect(client.app.state.db_path)
    conn.execute(
        "INSERT INTO videos (video_id, channel_slug, title, published_at, status, discovered_at, file_path) "
        "VALUES (?, 'example-channel', 'An episode', '2024-01-01T00:00:00+00:00', ?, "
        "'2024-01-01T00:00:00+00:00', ?)",
        (video_id, status, file_path),
    )
    conn.commit()
    conn.close()


def _status(client, video_id):
    conn = connect(client.app.state.db_path)
    try:
        return conn.execute("SELECT status FROM videos WHERE video_id = ?", (video_id,)).fetchone()["status"]
    finally:
        conn.close()


def test_mcp_requires_a_token(client):
    response = _rpc(client, None, "tools/list")
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


def test_mcp_rejects_an_unknown_token(client, token):
    assert _rpc(client, "pm_wrong", "tools/list").status_code == 401
    response = client.post("/mcp", json={}, headers={**HEADERS, "Authorization": f"Basic {token}"})
    assert response.status_code == 401


def test_mcp_initialize_and_list_tools(client, token):
    response = _rpc(
        client,
        token,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
    )
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "podmachine"

    tools = {t["name"]: t for t in _rpc(client, token, "tools/list").json()["result"]["tools"]}
    assert set(tools) == {
        "list_channels", "get_channel", "add_channel", "update_channel", "remove_channel",
        "delete_episode", "queue_episode", "sync_now", "sync_status",
    }
    # Category is an enum in the schema, so the model can pick a valid one.
    assert "Comedy" in json.dumps(tools["add_channel"]["inputSchema"])
    assert tools["remove_channel"]["annotations"]["destructiveHint"] is True


def test_list_channels(client, token):
    is_error, result = _call(client, token, "list_channels")
    assert not is_error
    [channel] = result["channels"]
    assert channel["slug"] == "example-channel"
    assert channel["category"] == "Comedy"
    assert channel["feed_url"] == "http://podmachine.local:8000/feeds/example-channel.xml"


def test_get_channel(client, token):
    _insert_video(client, "vid1", "done")
    is_error, result = _call(client, token, "get_channel", slug="example-channel")
    assert not is_error
    assert result["category"] == "Comedy"
    assert [e["video_id"] for e in result["episodes"]] == ["vid1"]


def test_get_unknown_channel_is_a_tool_error(client, token):
    is_error, text = _call(client, token, "get_channel", slug="nope")
    assert is_error and "nope" in text


def test_add_channel_resolves_handle_and_fetches_name(client, token, monkeypatch):
    monkeypatch.setattr("podmachine.youtube.fetch_channel_id", lambda url: "UChandle")
    monkeypatch.setattr("podmachine.channel_service.fetch_channel_name", lambda channel_id: "Handle Channel")
    is_error, result = _call(client, token, "add_channel", source="@somehandle", category="Technology")
    assert not is_error, result
    assert result["id"] == "UChandle"
    assert result["slug"] == "handle-channel"

    _, listing = _call(client, token, "list_channels")
    assert {c["slug"] for c in listing["channels"]} == {"example-channel", "handle-channel"}


def test_add_duplicate_channel_is_a_tool_error(client, token):
    is_error, text = _call(client, token, "add_channel", source="UC1", category="Comedy", name="Again")
    assert is_error and "already exists" in text


def test_add_channel_rejects_invalid_category(client, token):
    response = _rpc(
        client, token, "tools/call", {"name": "add_channel", "arguments": {"source": "UC2", "category": "Nope"}}
    )
    assert response.json()["result"]["isError"] is True


def test_update_channel_category_and_retention(client, token):
    is_error, result = _call(
        client, token, "update_channel", slug="example-channel", category="News", retention="count", keep_latest=5
    )
    assert not is_error, result
    assert result["category"] == "News"
    assert result["retention"]["keep_latest"] == 5

    _, result = _call(client, token, "update_channel", slug="example-channel", retention="default")
    assert result["retention"] is None
    assert result["category"] == "News"


def test_update_channel_rejects_count_without_keep_latest(client, token):
    is_error, _ = _call(client, token, "update_channel", slug="example-channel", retention="count")
    assert is_error
    _, result = _call(client, token, "get_channel", slug="example-channel")
    assert result["retention"] is None


def test_remove_channel(client, token):
    is_error, result = _call(client, token, "remove_channel", slug="example-channel")
    assert not is_error
    _, listing = _call(client, token, "list_channels")
    assert listing["channels"] == []


def test_delete_episode_tombstones_and_removes_file(client, token, tmp_path):
    media = tmp_path / "vid1.mp3"
    media.write_bytes(b"audio")
    _insert_video(client, "vid1", "done", file_path=str(media))
    is_error, _ = _call(client, token, "delete_episode", slug="example-channel", video_id="vid1")
    assert not is_error
    assert not media.exists()
    assert _status(client, "vid1") == "deleted"


def test_queue_episode_marks_pending_and_starts_a_sync(client, token, monkeypatch):
    started = []
    monkeypatch.setattr(client.app.state.sync, "start", lambda config, db_path: started.append(db_path) or True)
    _insert_video(client, "vid1", "baseline")
    is_error, result = _call(client, token, "queue_episode", slug="example-channel", video_id="vid1")
    assert not is_error
    assert result["sync_started"] is True
    assert _status(client, "vid1") == "pending"
    assert len(started) == 1


def test_queue_episode_rejects_done_episode(client, token):
    _insert_video(client, "vid1", "done")
    is_error, text = _call(client, token, "queue_episode", slug="example-channel", video_id="vid1")
    assert is_error and "done" in text


def test_sync_now_and_status(client, token, monkeypatch):
    monkeypatch.setattr(client.app.state.sync, "start", lambda config, db_path: client.app.state.sync._begin())
    is_error, result = _call(client, token, "sync_now")
    assert not is_error
    assert result["started"] is True and result["running"] is True
    _, status = _call(client, token, "sync_status")
    assert status["phase"] == "polling"
