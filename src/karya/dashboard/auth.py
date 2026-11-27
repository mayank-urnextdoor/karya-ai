"""Dashboard authentication: admin-token login, signed session cookie, CSRF.

Design
------
* The owner logs in with the existing ``KARYA_ADMIN_TOKEN`` (compared in constant time).
* A successful login creates a server-side session (random id, expiry, CSRF secret) held
  in memory. The cookie carries only ``<session id>.<HMAC-SHA256 signature>``; the
  signing key is derived from the admin token, so rotating the token invalidates every
  cookie. Restarting the process logs everyone out (sessions are not persisted).
* Cookies are ``HttpOnly``, ``SameSite=Strict``, scoped to the dashboard path and
  ``Secure`` when the request arrived over HTTPS.
* Every POST must carry the session's CSRF token (form field ``csrf_token`` or header
  ``X-CSRF-Token``) and, when the browser sends an ``Origin`` header, it must match the
  host. The login form itself uses a double-submit cookie.
* Failed logins are rate limited per client address.
* Nothing secret is ever rendered into templates or written to logs: templates only see
  the per-session CSRF token.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from fastapi import Request

from karya.security import constant_time_equals

__all__ = ["CSRF_FIELD", "LOGIN_CSRF_COOKIE", "SESSION_COOKIE", "Session", "SessionStore"]

SESSION_COOKIE = "karya_session"
LOGIN_CSRF_COOKIE = "karya_login_csrf"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"


@dataclass
class Session:
    id: str
    csrf: str
    expires_at: float


@dataclass
class SessionStore:
    """In-memory sessions for one dashboard instance."""

    admin_token: str | None
    ttl_seconds: int = 12 * 3600
    max_failures: int = 5
    failure_window_seconds: int = 300
    _sessions: dict[str, Session] = field(default_factory=dict)
    _failures: dict[str, deque[float]] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return bool(self.admin_token)

    # ---------------------------------------------------------------- tokens
    def _key(self) -> bytes:
        assert self.admin_token
        return hmac.new(
            self.admin_token.encode(), b"karya.dashboard.session.v1", hashlib.sha256
        ).digest()

    def _sign(self, value: str) -> str:
        return hmac.new(self._key(), value.encode(), hashlib.sha256).hexdigest()

    def check_token(self, candidate: str) -> bool:
        if not self.admin_token:
            return False
        return constant_time_equals(candidate, self.admin_token)

    # ---------------------------------------------------------- rate limiting
    def too_many_failures(self, client: str) -> bool:
        attempts = self._failures.get(client)
        if not attempts:
            return False
        cutoff = time.monotonic() - self.failure_window_seconds
        while attempts and attempts[0] < cutoff:
            attempts.popleft()
        return len(attempts) >= self.max_failures

    def record_failure(self, client: str) -> None:
        self._failures.setdefault(client, deque()).append(time.monotonic())

    def clear_failures(self, client: str) -> None:
        self._failures.pop(client, None)

    # --------------------------------------------------------------- sessions
    def create(self) -> tuple[Session, str]:
        """Start a session; returns it with the signed cookie value."""
        self._purge()
        session = Session(
            id=secrets.token_urlsafe(32),
            csrf=secrets.token_urlsafe(32),
            expires_at=time.time() + self.ttl_seconds,
        )
        self._sessions[session.id] = session
        return session, f"{session.id}.{self._sign(session.id)}"

    def load(self, cookie: str | None) -> Session | None:
        if not cookie or not self.enabled:
            return None
        session_id, _, signature = cookie.rpartition(".")
        if not session_id or not constant_time_equals(signature, self._sign(session_id)):
            return None
        session = self._sessions.get(session_id)
        if session is None or session.expires_at < time.time():
            self._sessions.pop(session_id, None)
            return None
        return session

    def destroy(self, session: Session) -> None:
        self._sessions.pop(session.id, None)

    def _purge(self) -> None:
        now = time.time()
        for key in [k for k, s in self._sessions.items() if s.expires_at < now]:
            del self._sessions[key]


def csrf_ok(request: Request, session: Session, form: dict[str, str]) -> bool:
    supplied = request.headers.get(CSRF_HEADER) or form.get(CSRF_FIELD, "")
    return bool(supplied) and constant_time_equals(supplied, session.csrf)


def same_origin(request: Request) -> bool:
    """Reject cross-site POSTs when the browser tells us where they came from."""
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return origin is None
    return urlsplit(origin).netloc == request.headers.get("host", "")


def client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"
