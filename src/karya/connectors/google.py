"""Google Sheets and Google Calendar stores (service-account auth).

Requires the ``google`` extra: ``pip install "karya[google]"``.

:class:`GoogleSheetsStore` implements :class:`~karya.connectors.stores.SheetsStore` over one
spreadsheet. The first row of each tab is the header row; rows are mapped to
``dict[str, str]`` by header name and ``Row.index`` is the 0-based data-row number
(sheet row ``index + 2``), stable as long as nobody deletes or sorts rows in the sheet.
Values are written with ``valueInputOption=RAW`` so customer text such as ``=HYPERLINK(...)``
is stored as text, never evaluated as a formula. Updates write only the changed cells.

:class:`GoogleCalendarStore` implements :class:`~karya.connectors.stores.CalendarStore` over
one calendar. Karya fields without a Google equivalent (attendee name/phone/email,
metadata, the ``completed`` status) live in the event's private extended properties;
attendees are not invited (service accounts cannot invite without domain-wide
delegation, and invitations would leak the customer's address). Cancelling sets the
Google status to ``cancelled``. :meth:`GoogleCalendarStore.find_free_slots` asks the
free/busy API for busy intervals and reuses :func:`compute_free_slots`, so the slot
semantics are identical to :class:`InMemoryCalendarStore`.

The Google client library is synchronous; calls run in worker threads. Rate-limit and
quota errors (429, 403 ``rateLimitExceeded``/``userRateLimitExceeded``) and 5xx are retried
with exponential backoff.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import random
import re
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel, SecretStr

from karya.connectors.stores import (
    CalendarEvent,
    CalendarEventUpdate,
    EventStatus,
    NewCalendarEvent,
    Row,
    Slot,
    compute_free_slots,
)
from karya.profile import TimeWindow

__all__ = [
    "GoogleCalendarStore",
    "GoogleConfigError",
    "GoogleSettings",
    "GoogleSheetsStore",
    "build_service",
    "column_letter",
]

log = logging.getLogger("karya.connectors.google")

SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/calendar",
)
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RETRY_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "backendError"})
_PRIVATE_LIMIT = 1024
T = TypeVar("T")


class GoogleConfigError(ValueError):
    pass


class GoogleSettings(BaseModel):
    service_account_file: str | None = None
    service_account_json: SecretStr | None = None
    spreadsheet_id: str | None = None
    calendar_id: str | None = None
    max_retries: int = 5
    backoff_base: float = 1.0
    backoff_max: float = 32.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **options: Any) -> GoogleSettings:
        """Credentials from ``GOOGLE_APPLICATION_CREDENTIALS`` (a key file path) or
        ``KARYA_GOOGLE_SERVICE_ACCOUNT_JSON`` (the key JSON itself). ``spreadsheet_id`` and
        ``calendar_id`` come from ``karya.yaml`` or ``KARYA_GOOGLE_SPREADSHEET_ID`` /
        ``KARYA_GOOGLE_CALENDAR_ID``."""
        if "service_account_json" in options:
            raise GoogleConfigError("put the service-account key in the environment")
        env = os.environ if env is None else env
        values: dict[str, Any] = dict(options)
        if env.get("KARYA_GOOGLE_SERVICE_ACCOUNT_JSON"):
            values["service_account_json"] = env["KARYA_GOOGLE_SERVICE_ACCOUNT_JSON"]
        if env.get("GOOGLE_APPLICATION_CREDENTIALS"):
            values.setdefault("service_account_file", env["GOOGLE_APPLICATION_CREDENTIALS"])
        for field, var in (
            ("spreadsheet_id", "KARYA_GOOGLE_SPREADSHEET_ID"),
            ("calendar_id", "KARYA_GOOGLE_CALENDAR_ID"),
        ):
            if env.get(var):
                values[field] = env[var]
        if not values.get("service_account_file") and not values.get("service_account_json"):
            raise GoogleConfigError(
                "set GOOGLE_APPLICATION_CREDENTIALS (key file path) or "
                "KARYA_GOOGLE_SERVICE_ACCOUNT_JSON"
            )
        return cls.model_validate(values)

    def credentials(self) -> Any:
        service_account: Any = importlib.import_module("google.oauth2.service_account")
        if self.service_account_json is not None:
            info = json.loads(self.service_account_json.get_secret_value())
            return service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        return service_account.Credentials.from_service_account_file(
            self.service_account_file, scopes=SCOPES
        )


def build_service(api: str, version: str, *, credentials: Any = None, http: Any = None) -> Any:
    """Build a Google API client from the bundled (offline) discovery document."""
    build = importlib.import_module("googleapiclient.discovery").build
    if http is not None:
        return build(api, version, http=http, cache_discovery=False, static_discovery=True)
    return build(
        api, version, credentials=credentials, cache_discovery=False, static_discovery=True
    )


def _http_error_info(exc: Exception) -> tuple[int, set[str]] | None:
    """(status, reasons) for a googleapiclient HttpError, else ``None``."""
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    if status is None:
        return None
    reasons: set[str] = set()
    content = getattr(exc, "content", b"")
    try:
        data = json.loads(content.decode() if isinstance(content, bytes) else content)
        for err in data.get("error", {}).get("errors", []) or []:
            if err.get("reason"):
                reasons.add(str(err["reason"]))
        if data.get("error", {}).get("status"):
            reasons.add(str(data["error"]["status"]))
    except (ValueError, AttributeError, TypeError):
        pass
    return int(status), reasons


class _GoogleBase:
    def __init__(
        self,
        service: Any,
        *,
        max_retries: int = 5,
        backoff_base: float = 1.0,
        backoff_max: float = 32.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._service = service
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._sleep = sleep

    def _execute(self, request: Any) -> Any:
        for attempt in range(self._max_retries + 1):
            try:
                return request.execute(num_retries=0)
            except (ConnectionError, TimeoutError) as exc:
                if attempt == self._max_retries:
                    raise
                log.info("Google API network error (%s); retrying", type(exc).__name__)
            except Exception as exc:
                info = _http_error_info(exc)
                if info is None or attempt == self._max_retries:
                    raise
                status, reasons = info
                quota = status == 403 and bool(reasons & _RETRY_REASONS)
                if status not in _RETRY_STATUSES and not quota:
                    raise
                log.info("Google API %s %s; retry %d", status, sorted(reasons), attempt + 1)
            delay = min(self._backoff_base * (2**attempt), self._backoff_max)
            self._sleep(delay + random.random() * 0.5 * self._backoff_base)  # noqa: S311
        raise AssertionError("unreachable")  # pragma: no cover

    async def _run(self, fn: Callable[[], T]) -> T:
        return await asyncio.to_thread(fn)


# --------------------------------------------------------------------------- sheets
def column_letter(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    if index < 0:
        raise ValueError("column index must be >= 0")
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _quote(sheet: str) -> str:
    return "'" + sheet.replace("'", "''") + "'"


_ROW_IN_RANGE = re.compile(r"![A-Z]+(\d+)")


class GoogleSheetsStore(_GoogleBase):
    """A :class:`SheetsStore` over one spreadsheet; tabs are sheets."""

    def __init__(self, service: Any, spreadsheet_id: str, **kwargs: Any) -> None:
        super().__init__(service, **kwargs)
        self.spreadsheet_id = spreadsheet_id
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: GoogleSettings) -> GoogleSheetsStore:
        if not settings.spreadsheet_id:
            raise GoogleConfigError("sheets: spreadsheet_id is required")
        service = build_service("sheets", "v4", credentials=settings.credentials())
        return cls(
            service,
            settings.spreadsheet_id,
            max_retries=settings.max_retries,
            backoff_base=settings.backoff_base,
            backoff_max=settings.backoff_max,
        )

    def _values(self) -> Any:
        return self._service.spreadsheets().values()

    def _get(self, range_: str) -> list[list[str]]:
        try:
            result = self._execute(
                self._values().get(
                    spreadsheetId=self.spreadsheet_id,
                    range=range_,
                    majorDimension="ROWS",
                    valueRenderOption="FORMATTED_VALUE",
                )
            )
        except Exception as exc:
            info = _http_error_info(exc)
            if info is not None and info[0] == 400:
                raise KeyError(f"no sheet for range {range_!r}") from exc
            raise
        return [[str(c) for c in row] for row in result.get("values", [])]

    def _headers(self, sheet: str) -> list[str]:
        rows = self._get(f"{_quote(sheet)}!1:1")
        headers = [h.strip() for h in rows[0]] if rows else []
        if not headers:
            raise KeyError(f"sheet {sheet!r} has no header row")
        return headers

    def _read(self, sheet: str) -> tuple[list[str], list[Row]]:
        rows = self._get(_quote(sheet))
        if not rows or not any(h.strip() for h in rows[0]):
            raise KeyError(f"sheet {sheet!r} has no header row")
        headers = [h.strip() for h in rows[0]]
        data = [
            Row(
                index=i,
                values={h: (r[j] if j < len(r) else "") for j, h in enumerate(headers) if h},
            )
            for i, r in enumerate(rows[1:])
        ]
        return headers, data

    async def headers(self, sheet: str) -> list[str]:
        return [h for h in await self._run(lambda: self._headers(sheet)) if h]

    async def read_rows(self, sheet: str) -> list[Row]:
        _, rows = await self._run(lambda: self._read(sheet))
        return rows

    async def find_rows(self, sheet: str, **match: str) -> list[Row]:
        wanted = {k: v.strip().lower() for k, v in match.items()}
        return [
            row
            for row in await self.read_rows(sheet)
            if all(row.values.get(k, "").strip().lower() == v for k, v in wanted.items())
        ]

    async def append_row(self, sheet: str, values: dict[str, str]) -> Row:
        async with self._lock:
            return await self._run(lambda: self._append(sheet, values))

    def _append(self, sheet: str, values: dict[str, str]) -> Row:
        headers = self._headers(sheet)
        unknown = set(values) - {h for h in headers if h}
        if unknown:
            raise KeyError(f"unknown columns for {sheet!r}: {sorted(unknown)}")
        row = [str(values.get(h, "")) if h else "" for h in headers]
        result = self._execute(
            self._values().append(
                spreadsheetId=self.spreadsheet_id,
                range=f"{_quote(sheet)}!A1:{column_letter(len(headers) - 1)}1",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"majorDimension": "ROWS", "values": [row]},
            )
        )
        updated = str(result.get("updates", {}).get("updatedRange", ""))
        found = _ROW_IN_RANGE.search(updated)
        if found is None:
            raise RuntimeError(f"unexpected append response for {sheet!r}: {updated!r}")
        index = int(found.group(1)) - 2
        return Row(index=index, values={h: v for h, v in zip(headers, row, strict=True) if h})

    async def update_row(self, sheet: str, index: int, changes: dict[str, str]) -> Row:
        async with self._lock:
            return await self._run(lambda: self._update(sheet, index, changes))

    def _update(self, sheet: str, index: int, changes: dict[str, str]) -> Row:
        headers, rows = self._read(sheet)
        if not 0 <= index < len(rows):
            raise IndexError(f"row {index} out of range for {sheet!r}")
        columns = {h: i for i, h in enumerate(headers) if h}
        unknown = set(changes) - set(columns)
        if unknown:
            raise KeyError(f"unknown columns for {sheet!r}: {sorted(unknown)}")
        if changes:
            sheet_row = index + 2
            data = [
                {
                    "range": f"{_quote(sheet)}!{column_letter(columns[k])}{sheet_row}",
                    "majorDimension": "ROWS",
                    "values": [[str(v)]],
                }
                for k, v in changes.items()
            ]
            self._execute(
                self._values().batchUpdate(
                    spreadsheetId=self.spreadsheet_id,
                    body={"valueInputOption": "RAW", "data": data},
                )
            )
        merged = {**rows[index].values, **{k: str(v) for k, v in changes.items()}}
        return Row(index=index, values=merged)


# ------------------------------------------------------------------------- calendar
def _parse_when(value: dict[str, Any], tz: ZoneInfo) -> datetime:
    if value.get("dateTime"):
        parsed = datetime.fromisoformat(str(value["dateTime"]).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)
    if value.get("date"):  # all-day event: local midnight
        return datetime.combine(date.fromisoformat(str(value["date"])), datetime.min.time(), tz)
    raise ValueError("calendar event without start/end")


def _private(event: NewCalendarEvent, status: EventStatus) -> dict[str, str]:
    props = {
        "karya": "1",
        "karya_status": status,
        "attendee_name": event.attendee_name or "",
        "attendee_phone": event.attendee_phone or "",
        "attendee_email": event.attendee_email or "",
        "metadata": json.dumps(event.metadata, ensure_ascii=False, sort_keys=True, default=str),
    }
    too_long = [k for k, v in props.items() if len(v) > _PRIVATE_LIMIT]
    if too_long:
        raise ValueError(f"calendar fields too long for Google extended properties: {too_long}")
    return props


class GoogleCalendarStore(_GoogleBase):
    """A :class:`CalendarStore` over one Google calendar."""

    def __init__(
        self, service: Any, calendar_id: str, *, timezone: str = "UTC", **kwargs: Any
    ) -> None:
        super().__init__(service, **kwargs)
        self.calendar_id = calendar_id
        self.tz = ZoneInfo(timezone)

    @classmethod
    def from_settings(
        cls, settings: GoogleSettings, *, timezone: str = "UTC"
    ) -> GoogleCalendarStore:
        if not settings.calendar_id:
            raise GoogleConfigError("calendar: calendar_id is required")
        service = build_service("calendar", "v3", credentials=settings.credentials())
        return cls(
            service,
            settings.calendar_id,
            timezone=timezone,
            max_retries=settings.max_retries,
            backoff_base=settings.backoff_base,
            backoff_max=settings.backoff_max,
        )

    def _events(self) -> Any:
        return self._service.events()

    def _to_event(self, item: dict[str, Any]) -> CalendarEvent:
        private = (item.get("extendedProperties") or {}).get("private") or {}
        status: EventStatus = "confirmed"
        if item.get("status") == "cancelled":
            status = "cancelled"
        elif private.get("karya_status") == "completed":
            status = "completed"
        try:
            metadata = json.loads(private.get("metadata") or "{}")
        except ValueError:
            metadata = {}
        return CalendarEvent(
            id=str(item["id"]),
            title=str(item.get("summary", "")),
            description=str(item.get("description", "")),
            start=_parse_when(item.get("start") or {}, self.tz),
            end=_parse_when(item.get("end") or {}, self.tz),
            attendee_name=private.get("attendee_name") or None,
            attendee_phone=private.get("attendee_phone") or None,
            attendee_email=private.get("attendee_email") or None,
            metadata=metadata if isinstance(metadata, dict) else {},
            status=status,
        )

    def _body(self, event: NewCalendarEvent, status: EventStatus) -> dict[str, Any]:
        return {
            "summary": event.title,
            "description": event.description,
            "start": {"dateTime": event.start.isoformat()},
            "end": {"dateTime": event.end.isoformat()},
            "status": "cancelled" if status == "cancelled" else "confirmed",
            "extendedProperties": {"private": _private(event, status)},
        }

    async def list_events(
        self, start: datetime, end: datetime, *, include_cancelled: bool = False
    ) -> list[CalendarEvent]:
        def fetch() -> list[CalendarEvent]:
            found: list[CalendarEvent] = []
            token: str | None = None
            while True:
                page = self._execute(
                    self._events().list(
                        calendarId=self.calendar_id,
                        timeMin=start.isoformat(),
                        timeMax=end.isoformat(),
                        singleEvents=True,
                        orderBy="startTime",
                        showDeleted=include_cancelled,
                        maxResults=250,
                        pageToken=token,
                    )
                )
                for item in page.get("items", []):
                    if not (item.get("start") and item.get("end")):
                        continue  # deleted recurring instance without times
                    found.append(self._to_event(item))
                token = page.get("nextPageToken")
                if not token:
                    break
            return found

        events = await self._run(fetch)
        return sorted(
            (
                e
                for e in events
                if e.start < end
                and start < e.end
                and (include_cancelled or e.status != "cancelled")
            ),
            key=lambda e: e.start,
        )

    async def get_event(self, event_id: str) -> CalendarEvent | None:
        def fetch() -> CalendarEvent | None:
            try:
                item = self._execute(
                    self._events().get(calendarId=self.calendar_id, eventId=event_id)
                )
            except Exception as exc:
                info = _http_error_info(exc)
                if info is not None and info[0] in (404, 410):
                    return None
                raise
            return self._to_event(item)

        return await self._run(fetch)

    async def create_event(self, event: NewCalendarEvent) -> CalendarEvent:
        if event.end <= event.start:
            raise ValueError("event must end after it starts")
        body = self._body(event, "confirmed")
        item = await self._run(
            lambda: self._execute(self._events().insert(calendarId=self.calendar_id, body=body))
        )
        return self._to_event(item)

    async def update_event(self, event_id: str, changes: CalendarEventUpdate) -> CalendarEvent:
        current = await self.get_event(event_id)
        if current is None:
            raise KeyError(f"no event {event_id!r}")
        updated = current.model_copy(update=changes.model_dump(exclude_none=True))
        if updated.end <= updated.start:
            raise ValueError("event must end after it starts")
        body = self._body(updated, updated.status)
        item = await self._run(
            lambda: self._execute(
                self._events().patch(calendarId=self.calendar_id, eventId=event_id, body=body)
            )
        )
        return self._to_event(item)

    async def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        """Busy intervals from the free/busy API."""
        body = {
            "timeMin": start.isoformat(),
            "timeMax": end.isoformat(),
            "items": [{"id": self.calendar_id}],
        }
        result = await self._run(lambda: self._execute(self._service.freebusy().query(body=body)))
        calendar = (result.get("calendars") or {}).get(self.calendar_id) or {}
        if calendar.get("errors"):
            reasons = [e.get("reason") for e in calendar["errors"]]
            raise RuntimeError(f"free/busy failed for calendar: {reasons}")
        return [
            (
                _parse_when({"dateTime": b["start"]}, self.tz),
                _parse_when({"dateTime": b["end"]}, self.tz),
            )
            for b in calendar.get("busy", [])
        ]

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
        busy = await self.busy(day_start, day_start + timedelta(days=1))
        return compute_free_slots(
            day, windows=windows, duration=duration, tz=tz, busy=busy, not_before=not_before
        )
