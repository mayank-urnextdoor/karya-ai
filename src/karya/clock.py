"""Time sources.

Everything in karya that needs "now" asks a :class:`Clock` instead of calling
``datetime.now()`` directly. Production code uses :class:`SystemClock`; tests and the
offline demo use :class:`FakeClock`, which only moves when told to.

All clocks return timezone-aware UTC datetimes. Convert to the business timezone at the
edges (prompts, quiet hours, cron evaluation) with :meth:`BusinessProfile.tz`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable

__all__ = ["Clock", "FakeClock", "SystemClock", "ensure_aware", "utcnow"]


@runtime_checkable
class Clock(Protocol):
    """Source of the current time (always timezone-aware, UTC)."""

    def now(self) -> datetime: ...


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_aware(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime (naive values are assumed to be UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class SystemClock:
    """Wall-clock time."""

    def now(self) -> datetime:
        return utcnow()


class FakeClock:
    """A manually driven clock for tests, demos and replays."""

    def __init__(self, start: datetime) -> None:
        self._now = ensure_aware(start)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        self._now = ensure_aware(value)

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now
