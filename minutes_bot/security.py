"""Request-level protections: rate limits, same-origin checks and security headers."""
from __future__ import annotations

import os
import re
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

from flask import Flask, request

from .errors import PipelineError

_lock = threading.Lock()
_hits: dict[str, deque] = defaultdict(deque)

# name: (max events, window seconds)
LIMITS = {
    "signin_ip": (20, 15 * 60),
    "signin_account": (6, 15 * 60),   # failed attempts per account
    "signup_ip": (10, 60 * 60),
    "forgot_ip": (5, 60 * 60),
    "forgot_account": (3, 60 * 60),
    "reset_ip": (10, 60 * 60),
    "process_user": (30, 60 * 60),    # protects the free Speech quota
    "speech_token_user": (30, 60 * 60),  # live captions while recording
    "client_error_ip": (20, 60 * 60),  # browser error reports
    "share_user": (20, 60 * 60),       # sharing minutes by email
}


def client_ip() -> str:
    # App Service puts the caller first in X-Forwarded-For as "ip:port".
    forwarded = request.headers.get("X-Forwarded-For", "")
    first = forwarded.split(",")[0].strip() if forwarded else (request.remote_addr or "unknown")
    if first.count(":") == 1:  # IPv4 with port
        first = first.split(":")[0]
    return first


def _key(name: str, subject: str) -> str:
    return f"{name}:{subject}"


def is_limited(name: str, subject: str) -> bool:
    limit, window = LIMITS[name]
    now = time.monotonic()
    with _lock:
        hits = _hits[_key(name, subject)]
        while hits and now - hits[0] > window:
            hits.popleft()
        return len(hits) >= limit


def hit(name: str, subject: str) -> None:
    with _lock:
        _hits[_key(name, subject)].append(time.monotonic())


def check_and_hit(name: str, subject: str) -> None:
    """Count one attempt, or refuse it, in a single locked step so parallel requests
    (gunicorn runs several threads) can't all slip under the limit together."""
    limit, window = LIMITS[name]
    now = time.monotonic()
    with _lock:
        hits = _hits[_key(name, subject)]
        while hits and now - hits[0] > window:
            hits.popleft()
        if len(hits) >= limit:
            raise PipelineError("Too many attempts. Please wait a few minutes and try again.", 429)
        hits.append(now)


def clear(name: str, subject: str) -> None:
    with _lock:
        _hits.pop(_key(name, subject), None)


def reset_limits() -> None:
    with _lock:
        _hits.clear()


# No 'unsafe-inline': all script and CSS live in /static files, so an injected
# <script> or style attribute would be refused by the browser.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; "
       "img-src 'self' data:; media-src 'self' data: blob:; connect-src 'self'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'")


def csp() -> str:
    """The policy, plus Azure Speech's WebSocket for live captions when a region is set."""
    region = os.environ.get("AZURE_SPEECH_REGION", "")
    if not re.fullmatch(r"[a-z0-9]{2,30}", region):
        return CSP
    return CSP.replace("connect-src 'self'", f"connect-src 'self' wss://{region}.stt.speech.microsoft.com")


def install(app: Flask) -> None:
    @app.before_request
    def same_origin_for_writes():
        """Reject cross-site writes (defense in depth on top of SameSite=Lax cookies)."""
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("Origin")
            if origin and urlparse(origin).netloc != request.host:
                raise PipelineError("Cross-site requests are not allowed.", 403)

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("Content-Security-Policy", csp())
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "microphone=(self), camera=(), geolocation=()")
        if request.headers.get("X-Forwarded-Proto") == "https" or request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.path.startswith(("/auth/", "/meetings", "/process", "/tasks", "/account", "/speech/")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response
