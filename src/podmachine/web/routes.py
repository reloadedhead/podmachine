from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from podmachine.channel_service import add_channel_from_source
from podmachine.channels import (
    DuplicateChannelError,
    delete_channel,
    get_channel,
    list_channels,
    update_channel_category,
    update_channel_retention,
)
from podmachine.config import ChannelConfig, ITUNES_CATEGORIES, RetentionConfig
from podmachine.db import connect
from podmachine.processor import process_pending_videos, retry_video
from podmachine.queries import baseline_established, channel_status_rows, channel_videos, feed_state
from podmachine.retention import delete_episode
from podmachine.settings import get_default_retention, set_default_retention
from podmachine.tokens import create_token, list_tokens, revoke_token
from podmachine.web.auth import (
    clear_session_cookie,
    configured_secret,
    is_logged_in,
    require_admin,
    safe_next,
    secret_matches,
    set_session_cookie,
)

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
# Login/logout live outside the gated router: the login page has to be
# reachable without a session (but still 404s when no secret is configured).
auth_router = APIRouter(prefix="/admin")

def _sync_context(request: Request) -> dict:
    # One snapshot per render, so a response's partials all agree.
    return {"sync": request.app.state.sync.snapshot()}


STATIC_DIR = Path(__file__).parent / "static"


def static_url(name: str) -> str:
    # Version by mtime so browsers refetch after an upgrade instead of pairing
    # new HTML with a heuristically-cached old stylesheet.
    try:
        version = int((STATIC_DIR / name).stat().st_mtime)
    except OSError:
        return f"/static/{name}"
    return f"/static/{name}?v={version}"


templates = Jinja2Templates(directory=Path(__file__).parent / "templates", context_processors=[_sync_context])
templates.env.globals["static_url"] = static_url


def _find_channel(conn: sqlite3.Connection, slug: str) -> ChannelConfig:
    channel = get_channel(conn, slug)
    if channel is None:
        raise HTTPException(status_code=404, detail="Unknown channel")
    return channel


def _find_video(conn: sqlite3.Connection, slug: str, video_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT video_id, status, file_path FROM videos WHERE video_id = ? AND channel_slug = ?",
        (video_id, slug),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown video")
    return row


# Statuses eligible for the "Queue" action: never downloaded (baseline,
# skipped_short) or previously deleted. Not pending/downloading (already
# queued) or done (already downloaded) — those aren't offered the button.
# 'failed' has its own dedicated Retry action instead.
QUEUEABLE_STATUSES = {"baseline", "skipped_short", "deleted"}


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _render_login(request: Request, next_path: str, error: str | None = None, status_code: int = 200) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "login.html",
        {"next": next_path, "error": error},
        status_code=status_code,
    )


@auth_router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str | None = None) -> HTMLResponse:
    configured_secret(request)
    if is_logged_in(request):
        return RedirectResponse(safe_next(next), status_code=303)
    return _render_login(request, safe_next(next))


@auth_router.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, pin: str = Form(""), next: str = Form("")) -> HTMLResponse:
    secret = configured_secret(request)
    target = safe_next(next)
    throttle = request.app.state.login_throttle
    key = _client_key(request)
    if throttle.blocked(key):
        return _render_login(request, target, "Too many wrong attempts. Wait a few minutes and try again.", 429)
    if not secret_matches(pin, secret):
        throttle.record_failure(key)
        return _render_login(request, target, "That PIN isn't right. Try again.", 401)
    throttle.reset(key)
    response = RedirectResponse(target, status_code=303)
    set_session_cookie(response, request, secret)
    return response


@auth_router.post("/logout")
def logout(request: Request) -> RedirectResponse:
    configured_secret(request)
    response = RedirectResponse("/admin/login", status_code=303)
    clear_session_cookie(response)
    return response


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channels = channel_status_rows(conn, list_channels(conn))
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "dashboard.html", {"channels": channels, "categories": ITUNES_CATEGORIES, "error": None}
    )


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        default_retention = get_default_retention(conn)
        tokens_context = _tokens_context(request, conn)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request, "settings.html", {"default_retention": default_retention, "error": None, "tokens_ctx": tokens_context}
    )


def _tokens_context(request: Request, conn: sqlite3.Connection, **extra) -> dict:
    return {
        "tokens": list_tokens(conn),
        "mcp_url": f"{request.app.state.config.base_url}/mcp",
        "error": None,
        "new_token": None,
        "new_token_name": None,
        **extra,
    }


@router.post("/settings/tokens", response_class=HTMLResponse)
def action_create_token(request: Request, name: str = Form("")) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        try:
            token = create_token(conn, name)
        except ValueError as exc:
            context = _tokens_context(request, conn, error=str(exc))
        else:
            context = _tokens_context(request, conn, new_token=token, new_token_name=name.strip())
    finally:
        conn.close()
    status_code = 400 if context["error"] else 200
    return templates.TemplateResponse(request, "partials/api_tokens.html", context, status_code=status_code)


@router.post("/settings/tokens/{token_id}/revoke", response_class=HTMLResponse)
def action_revoke_token(request: Request, token_id: int) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        if not revoke_token(conn, token_id):
            raise HTTPException(status_code=404, detail="Unknown token")
        context = _tokens_context(request, conn)
    finally:
        conn.close()
    return templates.TemplateResponse(request, "partials/api_tokens.html", context)


@router.get("/partials/channels", response_class=HTMLResponse)
def channels_partial(request: Request) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channels = channel_status_rows(conn, list_channels(conn))
    finally:
        conn.close()
    return templates.TemplateResponse(request, "partials/channel_table.html", {"channels": channels, "error": None})


@router.get("/channels/{slug}", response_class=HTMLResponse)
def channel_detail(request: Request, slug: str) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channel = _find_channel(conn, slug)
        videos = channel_videos(conn, slug)
        baseline = baseline_established(conn, slug)
        feed = feed_state(conn, slug)
        default_retention = get_default_retention(conn)
    finally:
        conn.close()
    feed_url = f"{request.app.state.config.base_url}/feeds/{channel.slug}.xml"
    return templates.TemplateResponse(
        request,
        "channel_detail.html",
        {
            "channel": channel,
            "videos": videos,
            "baseline_established": baseline,
            "feed_state": feed,
            "default_retention": default_retention,
            "categories": ITUNES_CATEGORIES,
            "feed_url": feed_url,
            "error": None,
        },
    )


@router.get("/partials/channels/{slug}/videos", response_class=HTMLResponse)
def channel_videos_partial(request: Request, slug: str) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channel = _find_channel(conn, slug)
        videos = channel_videos(conn, slug)
        baseline = baseline_established(conn, slug)
        feed = feed_state(conn, slug)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "partials/video_table.html",
        {"channel": channel, "videos": videos, "baseline_established": baseline, "feed_state": feed},
    )


@router.post("/channels", response_class=HTMLResponse)
def action_add_channel(
    request: Request,
    channel_id: str = Form(...),
    name: str = Form(""),
    slug: str = Form(""),
    category: str = Form(...),
) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        error = None
        try:
            add_channel_from_source(conn, channel_id, category, name=name, slug=slug)
        except (DuplicateChannelError, ValidationError, ValueError) as exc:
            error = str(exc)

        if error:
            # Errors are shown inside the "Add channel" dialog itself (it stays
            # open on failure), not the channel table underneath it — retarget
            # this response there instead of the form's default hx-target.
            response = templates.TemplateResponse(
                request, "partials/add_channel_error.html", {"error": error}, status_code=400
            )
            response.headers["HX-Retarget"] = "#add-channel-error"
            response.headers["HX-Reswap"] = "innerHTML"
            return response

        channels = channel_status_rows(conn, list_channels(conn))
    finally:
        conn.close()
    return templates.TemplateResponse(request, "partials/channel_table.html", {"channels": channels, "error": None})


@router.post("/settings/retention", response_class=HTMLResponse)
def action_update_default_retention(
    request: Request,
    strategy: str = Form("none"),
    keep_latest: str = Form(""),
) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        error = None
        try:
            retention = RetentionConfig(strategy=strategy, keep_latest=int(keep_latest) if keep_latest else None)
            set_default_retention(conn, retention)
        except ValidationError as exc:
            error = str(exc)
        default_retention = get_default_retention(conn)
    finally:
        conn.close()
    status_code = 400 if error else 200
    return templates.TemplateResponse(
        request,
        "partials/default_retention.html",
        {"default_retention": default_retention, "error": error},
        status_code=status_code,
    )


@router.post("/channels/{slug}/delete", response_class=HTMLResponse)
def action_delete_channel(request: Request, slug: str) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        _find_channel(conn, slug)
        delete_channel(conn, slug)
        channels = channel_status_rows(conn, list_channels(conn))
    finally:
        conn.close()
    return templates.TemplateResponse(request, "partials/channel_table.html", {"channels": channels, "error": None})


@router.post("/channels/{slug}/settings", response_class=HTMLResponse)
def action_update_channel_settings(
    request: Request,
    slug: str,
    category: str = Form(...),
    strategy: str = Form(""),
    keep_latest: str = Form(""),
) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channel = _find_channel(conn, slug)
        error = None
        # Validate everything before writing anything, so a bad value in one
        # field can't leave the other half-applied.
        try:
            if category not in ITUNES_CATEGORIES:
                raise ValueError(f"{category!r} is not a valid Apple Podcasts category")
            retention = (
                RetentionConfig(strategy=strategy, keep_latest=int(keep_latest) if keep_latest else None)
                if strategy
                else None
            )
        except (ValidationError, ValueError) as exc:
            error = str(exc)
        else:
            update_channel_category(conn, slug, category)
            update_channel_retention(conn, slug, retention)
            channel = _find_channel(conn, slug)
        default_retention = get_default_retention(conn)
    finally:
        conn.close()
    status_code = 400 if error else 200
    return templates.TemplateResponse(
        request,
        "partials/channel_meta.html",
        {"channel": channel, "default_retention": default_retention, "categories": ITUNES_CATEGORIES, "error": error},
        status_code=status_code,
    )


@router.post("/channels/{slug}/videos/{video_id}/delete", response_class=HTMLResponse)
def action_delete_video(request: Request, slug: str, video_id: str) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channel = _find_channel(conn, slug)
        row = _find_video(conn, slug, video_id)
        delete_episode(conn, video_id, row["file_path"])
        videos = channel_videos(conn, slug)
        baseline = baseline_established(conn, slug)
        feed = feed_state(conn, slug)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "partials/video_table.html",
        {"channel": channel, "videos": videos, "baseline_established": baseline, "feed_state": feed},
    )


def _process_pending_now(conn: sqlite3.Connection, config) -> None:
    """Queue/Retry set a video's status to 'pending', but that alone just
    waits for the next scheduled cycle (up to poll_interval_minutes away).
    Process pending videos immediately instead, same as the "Process now"
    button, so the queued video actually starts downloading right away."""
    media_dir = config.data_dir / "media"
    channel_names = {c.slug: c.name for c in list_channels(conn)}
    process_pending_videos(conn, media_dir, channel_names)


@router.post("/channels/{slug}/videos/{video_id}/retry", response_class=HTMLResponse)
def action_retry_video(request: Request, slug: str, video_id: str) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channel = _find_channel(conn, slug)
        _find_video(conn, slug, video_id)
        retry_video(conn, video_id)
        _process_pending_now(conn, request.app.state.config)
        videos = channel_videos(conn, slug)
        baseline = baseline_established(conn, slug)
        feed = feed_state(conn, slug)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "partials/video_table.html",
        {"channel": channel, "videos": videos, "baseline_established": baseline, "feed_state": feed},
    )


@router.post("/channels/{slug}/videos/{video_id}/queue", response_class=HTMLResponse)
def action_queue_video(request: Request, slug: str, video_id: str) -> HTMLResponse:
    conn = connect(request.app.state.db_path)
    try:
        channel = _find_channel(conn, slug)
        row = _find_video(conn, slug, video_id)
        if row["status"] not in QUEUEABLE_STATUSES:
            raise HTTPException(status_code=400, detail=f"Video is {row['status']!r}, not queueable")
        retry_video(conn, video_id)
        _process_pending_now(conn, request.app.state.config)
        videos = channel_videos(conn, slug)
        baseline = baseline_established(conn, slug)
        feed = feed_state(conn, slug)
    finally:
        conn.close()
    return templates.TemplateResponse(
        request,
        "partials/video_table.html",
        {"channel": channel, "videos": videos, "baseline_established": baseline, "feed_state": feed},
    )


def _sync_update(request: Request) -> HTMLResponse:
    """Strip + button + table, all rendered from one sync snapshot."""
    conn = connect(request.app.state.db_path)
    try:
        rows = channel_status_rows(conn, list_channels(conn))
    finally:
        conn.close()
    return templates.TemplateResponse(request, "partials/sync_update.html", {"channels": rows, "error": None})


@router.post("/actions/sync", response_class=HTMLResponse)
def action_sync(request: Request) -> HTMLResponse:
    # No-op if a sync is already running: the response just shows its progress.
    request.app.state.sync.start(request.app.state.config, request.app.state.db_path)
    return _sync_update(request)


@router.get("/partials/sync", response_class=HTMLResponse)
def sync_progress(request: Request) -> HTMLResponse:
    return _sync_update(request)


@router.post("/actions/sync/dismiss", response_class=HTMLResponse)
def action_dismiss_sync(request: Request) -> HTMLResponse:
    request.app.state.sync.dismiss()
    return _sync_update(request)
