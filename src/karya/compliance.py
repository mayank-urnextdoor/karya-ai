"""Compliance primitives: opt-out detection, quiet hours and PII redaction.

These are pure functions so they can be unit-tested in isolation; the engine and the
outbound gateway (:mod:`karya.outbound`) wire them together.
"""

from __future__ import annotations

import copy
import logging
import re
import unicodedata
from datetime import datetime, time, timedelta
from typing import Any, Literal

from karya.profile import BusinessProfile, ComplianceSettings

__all__ = [
    "RedactingFilter",
    "classify_consent",
    "in_quiet_hours",
    "install_log_redaction",
    "next_allowed_send_time",
    "normalize",
    "redact",
    "uvicorn_log_config",
]

_PHONE = re.compile(r"(?<![\w+])(?:\+?\d[\d\s-]{8,}\d)(?!\w)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Spaced 12-digit form; unspaced long numbers are caught by the phone pattern anyway.
_AADHAAR = re.compile(r"(?<![\d+])\d{4} \d{4} \d{4}(?!\d)")
_PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")


def normalize(text: str) -> str:
    """Lower-case, strip accents/punctuation and collapse whitespace."""
    folded = unicodedata.normalize("NFKD", text).lower()
    cleaned = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in folded)
    return " ".join(cleaned.split())


def classify_consent(
    text: str, settings: ComplianceSettings
) -> Literal["opt_out", "opt_in"] | None:
    """Decide whether an inbound message is an opt-out or opt-in command.

    Only short, command-like messages count ("STOP", "please stop", "band karo") so that
    "can you stop by tomorrow?" is not treated as an unsubscribe request.
    """
    normalized = normalize(text)
    if not normalized or len(normalized.split()) > 4:
        return None
    padded = f" {normalized} "
    for keyword in settings.opt_out_keywords:
        if f" {normalize(keyword)} " in padded:
            return "opt_out"
    for keyword in settings.opt_in_keywords:
        if f" {normalize(keyword)} " in padded:
            return "opt_in"
    return None


def in_quiet_hours(
    moment: datetime, profile: BusinessProfile, settings: ComplianceSettings
) -> bool:
    return settings.quiet_hours.contains(profile.local(moment).time())


def next_allowed_send_time(
    moment: datetime, profile: BusinessProfile, settings: ComplianceSettings
) -> datetime:
    """Return ``moment`` if sending is allowed now, else when quiet hours end."""
    if not in_quiet_hours(moment, profile, settings):
        return moment
    end: time = settings.quiet_hours.end
    candidate = profile.next_local_time(moment - timedelta(microseconds=1), end)
    return candidate


def redact(text: str) -> str:
    """Mask phone numbers, emails, Aadhaar-like and PAN-like numbers."""
    text = _EMAIL.sub("[email]", text)
    text = _AADHAAR.sub("[id-number]", text)
    text = _PAN.sub("[pan]", text)

    def _mask_phone(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        return f"[phone ..{digits[-2:]}]" if len(digits) >= 10 else match.group(0)

    return _PHONE.sub(_mask_phone, text)


class RedactingFilter(logging.Filter):
    """A logging filter that redacts PII from the rendered message.

    uvicorn's access formatter needs the record's ``args`` tuple (client, method, path,
    ...), so for those records each string argument is redacted in place instead.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
            return True
        record.msg = redact(record.getMessage())
        record.args = None
        return True


def uvicorn_log_config() -> dict[str, Any]:
    """uvicorn's default logging config with :class:`RedactingFilter` on its handlers.

    uvicorn installs its own handlers (not the root ones) for ``uvicorn.error`` and the
    access log, so :func:`install_log_redaction` does not reach them; pass this as
    ``uvicorn.run(..., log_config=uvicorn_log_config())``. Request paths can carry phone
    numbers (dashboard conversation URLs), so the access log needs it too.
    """
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["redact"] = {"()": RedactingFilter}
    for handler in config["handlers"].values():
        handler["filters"] = [*handler.get("filters", []), "redact"]
    return config


def install_log_redaction(handler: logging.Handler | None = None) -> None:
    """Attach :class:`RedactingFilter` to ``handler`` (default: every root handler).

    Filters are attached to handlers rather than loggers because logger-level filters do
    not apply to records emitted by child loggers such as ``karya.engine``.
    """
    handlers = [handler] if handler is not None else logging.getLogger().handlers
    for item in handlers:
        if not any(isinstance(f, RedactingFilter) for f in item.filters):
            item.addFilter(RedactingFilter())
