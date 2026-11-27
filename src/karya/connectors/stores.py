"""Data-store interfaces (spreadsheet rows, calendar events) and in-memory fakes.

Real implementations (Google Sheets, Google Calendar, ...) implement the same
:class:`SheetsStore` / :class:`CalendarStore` protocols. Free-slot finding is shared via
:func:`compute_free_slots` so a real calendar only needs to supply busy intervals.

Conventions every implementation must follow:

* All datetimes crossing the interface are timezone-aware.
* Sheet rows are ``dict[str, str]`` keyed by header name; ``row_index`` is 0-based over
  data rows (the header row is not counted) and is stable for the life of a row.
* Cancelled calendar events keep their id and are returned by ``list_events`` with
  ``status="cancelled"`` only when ``include_cancelled=True``.
"""

from __future__ import annotations

import csv
import io
import itertools
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from karya.profile import TimeWindow

__all__ = [
    "CalendarEvent",
    "CalendarEventUpdate",
    "CalendarStore",
    "InMemoryCalendarStore",
    "InMemorySheetsStore",
    "NewCalendarEvent",
    "Row",
    "SheetsStore",
    "Slot",
    "compute_free_slots",
]


# --------------------------------------------------------------------------- sheets
class Row(BaseModel):
    index: int
    values: dict[str, str]


@runtime_checkable
class SheetsStore(Protocol):
    """Row-oriented access to named sheets (tabs) of a spreadsheet."""

    async def headers(self, sheet: str) -> list[str]: ...

    async def read_rows(self, sheet: str) -> list[Row]: ...

    async def find_rows(self, sheet: str, **match: str) -> list[Row]:
        """Rows whose columns equal every ``match`` value (case-insensitive)."""
        ...

    async def append_row(self, sheet: str, values: dict[str, str]) -> Row: ...

    async def update_row(self, sheet: str, index: int, changes: dict[str, str]) -> Row: ...


class InMemorySheetsStore:
    """A :class:`SheetsStore` backed by dicts; can be seeded from CSV files."""

    def __init__(self) -> None:
        self._headers: dict[str, list[str]] = {}
        self._rows: dict[str, list[dict[str, str]]] = {}

    def load_csv(self, sheet: str, source: str | Path) -> None:
        text = Path(source).read_text(encoding="utf-8")
        reader = csv.DictReader(io.StringIO(text))
        self._headers[sheet] = list(reader.fieldnames or [])
        self._rows[sheet] = [{k: (v or "") for k, v in row.items()} for row in reader]

    def create_sheet(self, sheet: str, headers: Iterable[str]) -> None:
        self._headers[sheet] = list(headers)
        self._rows.setdefault(sheet, [])

    def has_sheet(self, sheet: str) -> bool:
        return sheet in self._rows

    def header_names(self, sheet: str) -> list[str]:
        """Headers of ``sheet`` (synchronous; empty if the sheet does not exist)."""
        return list(self._headers.get(sheet, []))

    def add_rows(self, sheet: str, rows: Iterable[Mapping[str, str]]) -> None:
        """Append rows synchronously (seeding); unknown columns are ignored."""
        headers = self._headers[sheet]
        self._require(sheet).extend({h: str(r.get(h, "") or "") for h in headers} for r in rows)

    def _require(self, sheet: str) -> list[dict[str, str]]:
        if sheet not in self._rows:
            raise KeyError(f"no sheet named {sheet!r}")
        return self._rows[sheet]

    async def headers(self, sheet: str) -> list[str]:
        self._require(sheet)
        return list(self._headers[sheet])

    async def read_rows(self, sheet: str) -> list[Row]:
        return [Row(index=i, values=dict(v)) for i, v in enumerate(self._require(sheet))]

    async def find_rows(self, sheet: str, **match: str) -> list[Row]:
        wanted = {k: v.strip().lower() for k, v in match.items()}
        return [
            row
            for row in await self.read_rows(sheet)
            if all(row.values.get(k, "").strip().lower() == v for k, v in wanted.items())
        ]

    async def append_row(self, sheet: str, values: dict[str, str]) -> Row:
        rows = self._require(sheet)
        headers = self._headers[sheet]
        unknown = set(values) - set(headers)
        if unknown:
            raise KeyError(f"unknown columns for {sheet!r}: {sorted(unknown)}")
        rows.append({h: values.get(h, "") for h in headers})
        return Row(index=len(rows) - 1, values=dict(rows[-1]))

    async def update_row(self, sheet: str, index: int, changes: dict[str, str]) -> Row:
        rows = self._require(sheet)
        if not 0 <= index < len(rows):
            raise IndexError(f"row {index} out of range for {sheet!r}")
        unknown = set(changes) - set(self._headers[sheet])
        if unknown:
            raise KeyError(f"unknown columns for {sheet!r}: {sorted(unknown)}")
        rows[index].update(changes)
        return Row(index=index, values=dict(rows[index]))


# ------------------------------------------------------------------------- calendar
EventStatus = Literal["confirmed", "cancelled", "completed"]


class Slot(BaseModel):
    start: datetime
    end: datetime


class NewCalendarEvent(BaseModel):
    title: str
    start: datetime
    end: datetime
    description: str = ""
    attendee_name: str | None = None
    attendee_phone: str | None = None
    attendee_email: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class CalendarEvent(NewCalendarEvent):
    id: str
    status: EventStatus = "confirmed"


class CalendarEventUpdate(BaseModel):
    """Partial update; ``None`` fields are left unchanged."""

    title: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    description: str | None = None
    status: EventStatus | None = None
    metadata: dict[str, Any] | None = None


@runtime_checkable
class CalendarStore(Protocol):
    """A single bookable calendar (e.g. one doctor or one salon chair)."""

    async def list_events(
        self, start: datetime, end: datetime, *, include_cancelled: bool = False
    ) -> list[CalendarEvent]:
        """Events overlapping ``[start, end)``, ordered by start."""
        ...

    async def get_event(self, event_id: str) -> CalendarEvent | None: ...

    async def create_event(self, event: NewCalendarEvent) -> CalendarEvent: ...

    async def update_event(self, event_id: str, changes: CalendarEventUpdate) -> CalendarEvent: ...

    async def find_free_slots(
        self,
        day: date,
        *,
        windows: list[TimeWindow],
        duration: timedelta,
        tz: ZoneInfo,
        not_before: datetime | None = None,
    ) -> list[Slot]:
        """Free slots of ``duration`` on local ``day`` inside the opening ``windows``."""
        ...


def compute_free_slots(
    day: date,
    *,
    windows: list[TimeWindow],
    duration: timedelta,
    tz: ZoneInfo,
    busy: Iterable[tuple[datetime, datetime]],
    not_before: datetime | None = None,
    step: timedelta | None = None,
) -> list[Slot]:
    """Pure slot finder: walk each window in ``step`` increments, skip overlaps with ``busy``."""
    if duration <= timedelta(0):
        raise ValueError("duration must be positive")
    step = step or duration
    busy_list = sorted(busy)
    slots: list[Slot] = []
    for window in windows:
        cursor = datetime.combine(day, window.start, tzinfo=tz)
        window_end = datetime.combine(day, window.end, tzinfo=tz)
        while cursor + duration <= window_end:
            slot_end = cursor + duration
            overlaps = any(b_start < slot_end and cursor < b_end for b_start, b_end in busy_list)
            if not overlaps and (not_before is None or cursor >= not_before):
                slots.append(Slot(start=cursor, end=slot_end))
            cursor += step
    return slots


class InMemoryCalendarStore:
    """A :class:`CalendarStore` that keeps events in a dict (ids: ``apt_0001``, ...)."""

    def __init__(self) -> None:
        self._events: dict[str, CalendarEvent] = {}
        self._ids = itertools.count(1)

    async def list_events(
        self, start: datetime, end: datetime, *, include_cancelled: bool = False
    ) -> list[CalendarEvent]:
        found = [
            e
            for e in self._events.values()
            if e.start < end and start < e.end and (include_cancelled or e.status != "cancelled")
        ]
        return sorted(found, key=lambda e: e.start)

    async def get_event(self, event_id: str) -> CalendarEvent | None:
        return self._events.get(event_id)

    async def create_event(self, event: NewCalendarEvent) -> CalendarEvent:
        if event.end <= event.start:
            raise ValueError("event must end after it starts")
        created = CalendarEvent(id=f"apt_{next(self._ids):04d}", **event.model_dump())
        self._events[created.id] = created
        return created

    async def update_event(self, event_id: str, changes: CalendarEventUpdate) -> CalendarEvent:
        current = self._events.get(event_id)
        if current is None:
            raise KeyError(f"no event {event_id!r}")
        patch = changes.model_dump(exclude_none=True)
        updated = current.model_copy(update=patch)
        if updated.end <= updated.start:
            raise ValueError("event must end after it starts")
        self._events[event_id] = updated
        return updated

    async def find_free_slots(
        self,
        day: date,
        *,
        windows: list[TimeWindow],
        duration: timedelta,
        tz: ZoneInfo,
        not_before: datetime | None = None,
    ) -> list[Slot]:
        day_start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
        events = await self.list_events(day_start, day_start + timedelta(days=1))
        return compute_free_slots(
            day,
            windows=windows,
            duration=duration,
            tz=tz,
            busy=[(e.start, e.end) for e in events],
            not_before=not_before,
        )
