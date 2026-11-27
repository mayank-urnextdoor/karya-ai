"""Small security primitives shared by the admin API, the dashboard and connectors."""

from __future__ import annotations

import hmac
import os
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.requests import Request

__all__ = [
    "MIN_ADMIN_TOKEN_CHARS",
    "AdminTokenError",
    "FailureLimiter",
    "check_admin_token",
    "constant_time_equals",
    "trust_proxy_from_env",
]

MIN_ADMIN_TOKEN_CHARS = 24


class AdminTokenError(ValueError):
    """``KARYA_ADMIN_TOKEN`` is set but too weak to protect the admin API and dashboard."""


def constant_time_equals(supplied: str, expected: str) -> bool:
    """Compare two secrets in constant time.

    Compares UTF-8 bytes: :func:`hmac.compare_digest` raises ``TypeError`` for ``str``
    arguments with non-ASCII characters, which an attacker controls in headers, cookies
    and form fields (that would be a 500 instead of a 401/403).
    """
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def check_admin_token(token: str | None) -> None:
    """Refuse an admin token shorter than :data:`MIN_ADMIN_TOKEN_CHARS` (``None`` passes:
    the admin API and dashboard are then disabled)."""
    if token is not None and len(token) < MIN_ADMIN_TOKEN_CHARS:
        raise AdminTokenError(
            f"KARYA_ADMIN_TOKEN is too short ({len(token)} characters); use at least "
            f"{MIN_ADMIN_TOKEN_CHARS} random characters, for example the output of: "
            'python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )


def trust_proxy_from_env(env: Mapping[str, str] | None = None) -> bool:
    """``KARYA_TRUST_PROXY=1`` (or ``true``/``yes``) turns on ``X-Forwarded-For``."""
    value = (os.environ if env is None else env).get("KARYA_TRUST_PROXY", "")
    return value.strip().lower() in {"1", "true", "yes"}


@dataclass
class FailureLimiter:
    """Throttles failed admin authentications (API bearer token and dashboard login).

    * Per client: ``max_failures`` failures within ``window_seconds`` block that client
      until the oldest failure leaves the window.
    * Globally: ``max_global_failures`` failures from all clients together block every
      client. This bounds guessing when the client key can be varied (``X-Forwarded-For``
      is set by the client unless a proxy overwrites it). The trade-off: an attacker who
      produces that many failures can stop admin logins for one window; the CLI still
      works, and a 24+ character token makes guessing hopeless anyway.

    The client key is the socket peer address. Behind a reverse proxy every request has
    the proxy's address, so one bad client would throttle everybody; with
    ``trust_proxy`` the key is the last ``X-Forwarded-For`` entry (the one your proxy
    appended). Only enable it when karya is reachable solely through that proxy.
    """

    max_failures: int = 5
    window_seconds: float = 300.0
    max_global_failures: int = 100
    trust_proxy: bool = False
    now: Callable[[], float] = time.monotonic
    max_tracked_clients: int = 10_000
    _failures: dict[str, deque[float]] = field(default_factory=dict)
    _global: deque[float] = field(default_factory=deque)

    def client_key(self, request: Request) -> str:
        if self.trust_proxy:
            forwarded = request.headers.get("x-forwarded-for", "")
            hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
            if hops:
                return hops[-1][:100]
        return request.client.host if request.client else "unknown"

    def _trim(self, attempts: deque[float]) -> None:
        cutoff = self.now() - self.window_seconds
        while attempts and attempts[0] < cutoff:
            attempts.popleft()

    def blocked(self, client: str) -> bool:
        self._trim(self._global)
        if len(self._global) >= self.max_global_failures:
            return True
        attempts = self._failures.get(client)
        if not attempts:
            return False
        self._trim(attempts)
        return len(attempts) >= self.max_failures

    def record_failure(self, client: str) -> None:
        stamp = self.now()
        self._global.append(stamp)
        self._failures.setdefault(client, deque()).append(stamp)
        if len(self._failures) > self.max_tracked_clients:
            for key in list(self._failures):
                self._trim(self._failures[key])
                if not self._failures[key]:
                    del self._failures[key]

    def clear(self, client: str) -> None:
        self._failures.pop(client, None)
