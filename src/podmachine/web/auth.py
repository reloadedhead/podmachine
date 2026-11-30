from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import Response

# The admin UI has no users: one shared secret (config admin.password, shown
# as "PIN" in the UI) unlocks it. After a successful login the browser gets a
# signed session cookie instead of re-sending the secret on every request.
#
# The cookie is stateless: "<expiry>.<hmac>", where the HMAC key is derived
# from the configured secret. So sessions survive restarts, and changing
# admin.password in config.yaml logs every browser out.

SESSION_COOKIE = "podmachine_admin"
SESSION_MAX_AGE = 30 * 24 * 60 * 60  # 30 days
LOGIN_PATH = "/admin/login"

# Brute-force throttle: a PIN can be short, so after this many wrong attempts
# from one client within the window, further attempts are refused until the
# window passes.
MAX_FAILED_ATTEMPTS = 5
FAILED_ATTEMPT_WINDOW = 5 * 60


def _signing_key(secret: str) -> bytes:
    return hashlib.sha256(b"podmachine-admin-session\0" + secret.encode()).digest()


def _signature(secret: str, expiry: int) -> str:
    return hmac.new(_signing_key(secret), str(expiry).encode(), hashlib.sha256).hexdigest()


def make_session_token(secret: str, now: float | None = None) -> str:
    expiry = int(now if now is not None else time.time()) + SESSION_MAX_AGE
    return f"{expiry}.{_signature(secret, expiry)}"


def session_token_valid(token: str | None, secret: str, now: float | None = None) -> bool:
    if not token:
        return False
    expiry_str, _, signature = token.partition(".")
    try:
        expiry = int(expiry_str)
    except ValueError:
        return False
    if expiry < (now if now is not None else time.time()):
        return False
    return hmac.compare_digest(signature, _signature(secret, expiry))


def secret_matches(candidate: str, secret: str) -> bool:
    # Constant-time, so response timing doesn't leak the secret.
    return secrets.compare_digest(candidate.encode(), secret.encode())


def configured_secret(request: Request) -> str:
    """The admin secret, or 404 when none is configured, so an un-configured
    admin UI (login page included) isn't reachable at all on an otherwise
    unauthenticated LAN device."""
    secret = request.app.state.config.admin.password
    if not secret:
        raise HTTPException(status_code=404)
    return secret


def is_logged_in(request: Request) -> bool:
    secret = request.app.state.config.admin.password
    return bool(secret) and session_token_valid(request.cookies.get(SESSION_COOKIE), secret)


def safe_next(target: str | None) -> str:
    """Only redirect back to admin pages, never to another host."""
    if target and target.startswith("/admin/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/admin/"


def login_url(next_path: str | None = None) -> str:
    target = safe_next(next_path)
    if target == "/admin/":
        return LOGIN_PATH
    return f"{LOGIN_PATH}?next={quote(target, safe='/')}"


def set_session_cookie(response: Response, request: Request, secret: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        make_session_token(secret),
        max_age=SESSION_MAX_AGE,
        path="/admin",
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/admin")


def require_admin(request: Request) -> None:
    """Gate for every /admin/* route except the login page itself."""
    configured_secret(request)
    if is_logged_in(request):
        return

    if request.headers.get("HX-Request"):
        # An htmx call from a page whose session just expired: a 303 would be
        # followed and the login page swapped into a fragment, so tell htmx to
        # do a full-page navigation instead.
        current = request.headers.get("HX-Current-URL", "")
        path = "/admin/" + current.split("/admin/", 1)[1] if "/admin/" in current else None
        raise HTTPException(status_code=401, headers={"HX-Redirect": login_url(path)})

    path = request.url.path
    if request.url.query:
        path += "?" + request.url.query
    target = path if request.method == "GET" else None
    raise HTTPException(status_code=303, headers={"Location": login_url(target)})


class LoginThrottle:
    """In-memory count of recent failed logins per client address."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._failures.get(key, []) if now - t < FAILED_ATTEMPT_WINDOW]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def blocked(self, key: str, now: float | None = None) -> bool:
        with self._lock:
            return len(self._recent(key, now or time.time())) >= MAX_FAILED_ATTEMPTS

    def record_failure(self, key: str, now: float | None = None) -> None:
        now = now or time.time()
        with self._lock:
            self._failures[key] = self._recent(key, now) + [now]

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
