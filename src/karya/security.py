"""Small security primitives shared by the admin API, the dashboard and connectors."""

from __future__ import annotations

import hmac

__all__ = ["constant_time_equals"]


def constant_time_equals(supplied: str, expected: str) -> bool:
    """Compare two secrets in constant time.

    Compares UTF-8 bytes: :func:`hmac.compare_digest` raises ``TypeError`` for ``str``
    arguments with non-ASCII characters, which an attacker controls in headers, cookies
    and form fields (that would be a 500 instead of a 401/403).
    """
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
