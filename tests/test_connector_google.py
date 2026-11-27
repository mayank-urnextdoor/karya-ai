"""Google Sheets/Calendar stores, plus contract tests shared with the in-memory fakes.

The real ``google-api-python-client`` code path runs end to end against
:class:`FakeGoogleHttp`, a tiny offline emulation of the Sheets v4 values API and the
Calendar v3 events/freeBusy API at the HTTP layer (the client's ``http=`` hook). The same
contract tests run against :class:`InMemorySheetsStore`/:class:`InMemoryCalendarStore`
and the Google stores, so the semantics cannot drift apart.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("googleapiclient")
httplib2 = pytest.importorskip("httplib2")

from karya.connectors.google import (  # noqa: E402
    GoogleCalendarStore,
    GoogleConfigError,
    GoogleSettings,
    GoogleSheetsStore,
    build_service,
    column_letter,
)
from karya.connectors.stores import (  # noqa: E402
    CalendarEventUpdate,
    CalendarStore,
    InMemoryCalendarStore,
    InMemorySheetsStore,
    NewCalendarEvent,
    SheetsStore,
)
from karya.profile import TimeWindow  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 12, 8)
WINDOWS = [TimeWindow.parse("10:00-11:00"), TimeWindow.parse("17:00-18:00")]
SHEET = "Appointments"
HEADERS = ["date", "time", "patient", "phone", "status"]
SEED = [
    {
        "date": "2026-12-08",
        "time": "10:00",
        "patient": "Priya",
        "phone": "+91901",
        "status": "booked",
    },
    {"date": "2026-12-08", "time": "10:20", "patient": "Rahul", "phone": "+91902", "status": ""},
]


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 8, hour, minute, tzinfo=IST)


# ------------------------------------------------------------------ fake Google HTTP
def _split_range(value: str) -> tuple[str, str]:
    if value.startswith("'"):
        i, name = 1, ""
        while i < len(value):
            if value[i] == "'" and value[i + 1 : i + 2] == "'":
                name, i = name + "'", i + 2
            elif value[i] == "'":
                i += 1
                break
            else:
                name, i = name + value[i], i + 1
        rest = value[i:]
    else:
        name, _, rest = value.partition("!")
        rest = "!" + rest if rest else ""
    return name, rest.removeprefix("!")


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class FakeGoogleHttp:
    """Offline Sheets v4 + Calendar v3 emulation behind httplib2's ``request`` API."""

    def __init__(self) -> None:
        self.sheets: dict[str, list[list[str]]] = {}
        self.events: dict[str, dict[str, Any]] = {}
        self.calendar_tz = "Asia/Kolkata"
        self.ids = itertools.count(1)
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.fail_next: list[tuple[int, str]] = []
        self.page_size = 250

    # httplib2 interface ---------------------------------------------------------
    def request(
        self,
        uri: str,
        method: str = "GET",
        body: Any = None,
        headers: Any = None,
        redirections: int = 5,
        connection_type: Any = None,
    ) -> tuple[Any, bytes]:
        payload = json.loads(body) if body else None
        self.requests.append((method, uri, payload))
        if self.fail_next:
            status, reason = self.fail_next.pop(0)
            return self._error(status, reason)
        parts = urlsplit(uri)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        path = parts.path
        try:
            if path.startswith("/v4/spreadsheets/"):
                result = self._sheets(method, path, query, payload)
            elif path.startswith("/calendar/v3/"):
                result = self._calendar(method, path, query, payload)
            else:
                return self._error(404, "notFound")
        except LookupError as exc:
            return self._error(int(exc.args[0]), str(exc.args[1]))
        return httplib2.Response({"status": "200", "content-type": "application/json"}), (
            json.dumps(result).encode()
        )

    def _error(self, status: int, reason: str) -> tuple[Any, bytes]:
        body = {"error": {"code": status, "message": reason, "errors": [{"reason": reason}]}}
        return httplib2.Response({"status": str(status), "content-type": "application/json"}), (
            json.dumps(body).encode()
        )

    # sheets ---------------------------------------------------------------------
    def _rows(self, name: str) -> list[list[str]]:
        if name not in self.sheets:
            raise LookupError(400, f"Unable to parse range: {name}")
        return self.sheets[name]

    def _sheets(
        self, method: str, path: str, query: dict[str, str], payload: dict[str, Any] | None
    ) -> dict[str, Any]:
        tail = unquote(path.split("/values", 1)[1])
        if method == "POST" and tail == ":batchUpdate":
            assert payload is not None
            assert payload["valueInputOption"] == "RAW"
            for item in payload["data"]:
                name, cell = _split_range(item["range"])
                match = re.fullmatch(r"([A-Z]+)(\d+)", cell)
                assert match, cell
                rows = self._rows(name)
                r, c = int(match.group(2)) - 1, _col_index(match.group(1))
                while len(rows) <= r:
                    rows.append([])
                while len(rows[r]) <= c:
                    rows[r].append("")
                rows[r][c] = item["values"][0][0]
            return {"totalUpdatedCells": len(payload["data"])}
        rng = tail.removeprefix("/")
        if method == "POST" and rng.endswith(":append"):
            assert payload is not None
            assert query["valueInputOption"] == "RAW"
            assert query["insertDataOption"] == "INSERT_ROWS"
            name, _ = _split_range(rng.removesuffix(":append"))
            rows = self._rows(name)
            while rows and not any(rows[-1]):
                rows.pop()
            rows.extend([list(map(str, r)) for r in payload["values"]])
            n = len(rows)
            last = column_letter(len(payload["values"][0]) - 1)
            return {"updates": {"updatedRange": f"'{name}'!A{n}:{last}{n}"}}
        if method == "GET":
            name, cell = _split_range(rng)
            rows = self._rows(name)
            if cell == "1:1":
                rows = rows[:1]
            trimmed = [list(r) for r in rows]
            for r in trimmed:
                while r and r[-1] == "":
                    r.pop()
            while trimmed and not trimmed[-1]:
                trimmed.pop()
            return {"range": rng, "majorDimension": "ROWS", "values": trimmed}
        raise LookupError(400, f"unsupported {method} {path}")

    # calendar -------------------------------------------------------------------
    def _calendar(
        self, method: str, path: str, query: dict[str, str], payload: dict[str, Any] | None
    ) -> dict[str, Any]:
        if path == "/calendar/v3/freeBusy":
            assert payload is not None
            lo, hi = _parse_dt(payload["timeMin"]), _parse_dt(payload["timeMax"])
            busy = []
            for e in self._sorted():
                if e.get("status") == "cancelled" or "dateTime" not in e["start"]:
                    continue
                s, t = _parse_dt(e["start"]["dateTime"]), _parse_dt(e["end"]["dateTime"])
                if s < hi and lo < t:
                    busy.append(
                        {
                            "start": max(s, lo).astimezone(UTC).isoformat().replace("+00:00", "Z"),
                            "end": min(t, hi).astimezone(UTC).isoformat().replace("+00:00", "Z"),
                        }
                    )
            cal_id = payload["items"][0]["id"]
            return {"calendars": {cal_id: {"busy": busy}}}
        parts = unquote(path).split("/")
        # /calendar/v3/calendars/<id>/events[/<eventId>]
        event_id = parts[6] if len(parts) > 6 else None
        if method == "POST" and event_id is None:
            assert payload is not None
            item = {"id": f"gcal{next(self.ids):04d}", "status": "confirmed", **payload}
            self.events[item["id"]] = item
            return item
        if method == "GET" and event_id is None:
            lo, hi = _parse_dt(query["timeMin"]), _parse_dt(query["timeMax"])
            show_deleted = query.get("showDeleted") == "true"
            assert query["singleEvents"] == "true"
            found = [
                e
                for e in self._sorted()
                if self._overlaps(e, lo, hi) and (show_deleted or e.get("status") != "cancelled")
            ]
            start = int(query.get("pageToken") or 0)
            page = found[start : start + self.page_size]
            result: dict[str, Any] = {"timeZone": self.calendar_tz, "items": page}
            if start + self.page_size < len(found):
                result["nextPageToken"] = str(start + self.page_size)
            return result
        if event_id not in self.events:
            raise LookupError(404, "notFound")
        if method == "GET":
            return self.events[event_id]
        if method == "PATCH":
            assert payload is not None
            self.events[event_id] = {**self.events[event_id], **payload}
            return self.events[event_id]
        raise LookupError(400, f"unsupported {method} {path}")

    def _bounds(self, e: dict[str, Any]) -> tuple[datetime, datetime]:
        tz = ZoneInfo(self.calendar_tz)

        def when(v: dict[str, Any]) -> datetime:
            if "dateTime" in v:
                return _parse_dt(v["dateTime"])
            return datetime.combine(date.fromisoformat(v["date"]), datetime.min.time(), tz)

        return when(e["start"]), when(e["end"])

    def _overlaps(self, e: dict[str, Any], lo: datetime, hi: datetime) -> bool:
        s, t = self._bounds(e)
        return s < hi and lo < t

    def _sorted(self) -> list[dict[str, Any]]:
        return sorted(self.events.values(), key=lambda e: self._bounds(e)[0])


def no_sleep(_: float) -> None:
    return None


def google_sheets(http: FakeGoogleHttp) -> GoogleSheetsStore:
    return GoogleSheetsStore(
        build_service("sheets", "v4", http=http), "SPREADSHEET", sleep=no_sleep, max_retries=3
    )


def google_calendar(http: FakeGoogleHttp) -> GoogleCalendarStore:
    return GoogleCalendarStore(
        build_service("calendar", "v3", http=http),
        "clinic@group.calendar.google.com",
        timezone="Asia/Kolkata",
        sleep=no_sleep,
        max_retries=3,
    )


# ------------------------------------------------------------------ contract fixtures
@pytest.fixture(params=["memory", "google"])
def sheets(request: pytest.FixtureRequest) -> SheetsStore:
    if request.param == "memory":
        store = InMemorySheetsStore()
        store.create_sheet(SHEET, HEADERS)
        store._rows[SHEET].extend(dict(r) for r in SEED)
        return store
    http = FakeGoogleHttp()
    http.sheets[SHEET] = [list(HEADERS)] + [[r[h] for h in HEADERS] for r in SEED]
    return google_sheets(http)


@pytest.fixture(params=["memory", "google"])
def calendar(request: pytest.FixtureRequest) -> CalendarStore:
    if request.param == "memory":
        return InMemoryCalendarStore()
    return google_calendar(FakeGoogleHttp())


# -------------------------------------------------------------- sheets contract tests
async def test_sheets_contract_read_and_find(sheets: SheetsStore) -> None:
    assert isinstance(sheets, SheetsStore)
    assert await sheets.headers(SHEET) == HEADERS
    rows = await sheets.read_rows(SHEET)
    assert [r.index for r in rows] == [0, 1]
    assert rows[1].values == SEED[1]
    found = await sheets.find_rows(SHEET, patient="  PRIYA ", status="Booked")
    assert [r.index for r in found] == [0]
    assert await sheets.find_rows(SHEET, patient="nobody") == []


async def test_sheets_contract_append_and_update(sheets: SheetsStore) -> None:
    row = await sheets.append_row(SHEET, {"patient": "Asha", "time": "17:00"})
    assert row.index == 2
    assert row.values == {"date": "", "time": "17:00", "patient": "Asha", "phone": "", "status": ""}
    updated = await sheets.update_row(SHEET, 1, {"status": "cancelled"})
    assert updated.values["status"] == "cancelled"
    assert updated.values["patient"] == "Rahul"
    rows = await sheets.read_rows(SHEET)
    assert [r.values["patient"] for r in rows] == ["Priya", "Rahul", "Asha"]
    assert rows[1].values["status"] == "cancelled"
    assert rows[2].values["status"] == ""


async def test_sheets_contract_errors(sheets: SheetsStore) -> None:
    with pytest.raises(KeyError, match="unknown columns"):
        await sheets.append_row(SHEET, {"nope": "x"})
    with pytest.raises(KeyError, match="unknown columns"):
        await sheets.update_row(SHEET, 0, {"nope": "x"})
    with pytest.raises(IndexError):
        await sheets.update_row(SHEET, 99, {"status": "x"})
    with pytest.raises(KeyError):
        await sheets.read_rows("Missing")


# ------------------------------------------------------------ calendar contract tests
def _new(start: datetime, minutes: int = 20, **kw: Any) -> NewCalendarEvent:
    return NewCalendarEvent(
        title=kw.pop("title", "Consultation"),
        start=start,
        end=start + timedelta(minutes=minutes),
        **kw,
    )


async def test_calendar_contract_crud(calendar: CalendarStore) -> None:
    assert isinstance(calendar, CalendarStore)
    later = await calendar.create_event(_new(at(17)))
    first = await calendar.create_event(
        _new(
            at(10, 20),
            attendee_name="Priya",
            attendee_phone="+919000000101",
            metadata={"source": "whatsapp", "visit": 2},
        )
    )
    fetched = await calendar.get_event(first.id)
    assert fetched is not None
    assert fetched.attendee_phone == "+919000000101"
    assert fetched.metadata == {"source": "whatsapp", "visit": 2}
    assert fetched.start == at(10, 20) and fetched.status == "confirmed"
    listed = await calendar.list_events(at(0), at(23, 59))
    assert [e.id for e in listed] == [first.id, later.id]
    assert await calendar.list_events(at(10, 40), at(17)) == []  # half-open overlap

    done = await calendar.update_event(first.id, CalendarEventUpdate(status="completed"))
    assert done.status == "completed" and done.title == "Consultation"
    moved = await calendar.update_event(
        later.id, CalendarEventUpdate(start=at(17, 20), end=at(17, 40))
    )
    assert moved.start == at(17, 20)
    cancelled = await calendar.update_event(later.id, CalendarEventUpdate(status="cancelled"))
    assert cancelled.status == "cancelled"
    assert [e.id for e in await calendar.list_events(at(0), at(23, 59))] == [first.id]
    with_cancelled = await calendar.list_events(at(0), at(23, 59), include_cancelled=True)
    assert [e.status for e in with_cancelled] == ["completed", "cancelled"]


async def test_calendar_contract_errors(calendar: CalendarStore) -> None:
    with pytest.raises(ValueError, match="end after"):
        await calendar.create_event(NewCalendarEvent(title="x", start=at(10), end=at(10)))
    event = await calendar.create_event(_new(at(10)))
    with pytest.raises(ValueError, match="end after"):
        await calendar.update_event(event.id, CalendarEventUpdate(end=at(9)))
    with pytest.raises(KeyError):
        await calendar.update_event("missing", CalendarEventUpdate(title="x"))
    assert await calendar.get_event("missing") is None


async def test_free_slots_parity_between_fake_and_google() -> None:
    async def scenario(store: CalendarStore) -> list[tuple[datetime, datetime]]:
        await store.create_event(_new(at(10, 20)))
        await store.create_event(_new(at(17, 0), minutes=30))
        done = await store.create_event(_new(at(10, 40)))
        await store.update_event(done.id, CalendarEventUpdate(status="completed"))
        gone = await store.create_event(_new(at(17, 40)))
        await store.update_event(gone.id, CalendarEventUpdate(status="cancelled"))
        await store.create_event(_new(datetime(2026, 12, 9, 10, 0, tzinfo=IST)))  # other day
        slots = await store.find_free_slots(
            DAY,
            windows=WINDOWS,
            duration=timedelta(minutes=20),
            tz=IST,
            not_before=at(10, 0),
        )
        return [(s.start, s.end) for s in slots]

    fake = await scenario(InMemoryCalendarStore())
    real = await scenario(google_calendar(FakeGoogleHttp()))
    assert real == fake
    assert [f"{s:%H:%M}" for s, _ in fake] == ["10:00", "17:40"]


# ---------------------------------------------------------------- google specifics
async def test_sheets_writes_raw_values_and_quotes_sheet_names() -> None:
    http = FakeGoogleHttp()
    name = "Rahul's sheet"
    http.sheets[name] = [list(HEADERS)]
    store = google_sheets(http)
    row = await store.append_row(name, {"patient": '=HYPERLINK("http://evil")'})
    assert row.index == 0
    assert http.sheets[name][1][2] == '=HYPERLINK("http://evil")'
    await store.update_row(name, 0, {"status": "=1+1"})
    assert http.sheets[name][1][4] == "=1+1"
    append_uri = next(uri for m, uri, _ in http.requests if ":append" in uri)
    assert "valueInputOption=RAW" in append_uri
    assert "Rahul%27%27s" in append_uri  # apostrophe doubled inside the quoted name
    batch = next(p for m, uri, p in http.requests if "batchUpdate" in uri)
    assert batch is not None
    assert batch["data"] == [
        {"range": "'Rahul''s sheet'!E2", "majorDimension": "ROWS", "values": [["=1+1"]]}
    ]


async def test_sheets_update_writes_only_changed_cells() -> None:
    http = FakeGoogleHttp()
    http.sheets[SHEET] = [list(HEADERS)] + [[r[h] for h in HEADERS] for r in SEED]
    store = google_sheets(http)
    http.sheets[SHEET][2][2] = "Rahul K"  # someone edits the sheet meanwhile
    await store.update_row(SHEET, 1, {"status": "confirmed"})
    assert http.sheets[SHEET][2] == ["2026-12-08", "10:20", "Rahul K", "+91902", "confirmed"]


async def test_sheet_with_blank_rows_keeps_indices_stable() -> None:
    http = FakeGoogleHttp()
    http.sheets[SHEET] = [list(HEADERS), ["d", "t", "A", "", ""], [], ["d", "t", "B", "", "x"]]
    rows = await google_sheets(http).read_rows(SHEET)
    assert [r.index for r in rows] == [0, 1, 2]
    assert rows[1].values == dict.fromkeys(HEADERS, "")
    assert rows[2].values["patient"] == "B"


@pytest.mark.parametrize(
    ("failures", "succeeds"),
    [
        ([(429, "rateLimitExceeded"), (503, "backendError")], True),
        ([(403, "userRateLimitExceeded")], True),
        ([(403, "forbidden")], False),
        ([(500, "backendError")] * 4, False),
    ],
)
async def test_google_retry_policy(failures: list[tuple[int, str]], succeeds: bool) -> None:
    http = FakeGoogleHttp()
    http.sheets[SHEET] = [list(HEADERS)]
    delays: list[float] = []
    store = GoogleSheetsStore(
        build_service("sheets", "v4", http=http),
        "SPREADSHEET",
        sleep=delays.append,
        max_retries=3,
        backoff_base=1.0,
    )
    http.fail_next = list(failures)
    if succeeds:
        assert await store.headers(SHEET) == HEADERS
        assert len(delays) == len(failures)
        assert delays[0] >= 1.0 and (len(delays) < 2 or delays[1] >= 2.0)
    else:
        with pytest.raises(Exception, match=r"(forbidden|backendError)"):
            await store.headers(SHEET)


async def test_calendar_pagination_all_day_and_foreign_events() -> None:
    http = FakeGoogleHttp()
    http.page_size = 2
    store = google_calendar(http)
    for minute in (0, 20, 40):
        await store.create_event(_new(at(10, minute)))
    http.events["holiday"] = {
        "id": "holiday",
        "status": "confirmed",
        "summary": "Clinic offsite",
        "start": {"date": "2026-12-08"},
        "end": {"date": "2026-12-09"},
    }
    events = await store.list_events(at(0), at(23, 59))
    assert len(events) == 4
    holiday = next(e for e in events if e.id == "holiday")
    assert holiday.start == datetime(2026, 12, 8, tzinfo=IST)
    assert holiday.metadata == {} and holiday.attendee_name is None
    assert any("pageToken=2" in uri for _, uri, _ in http.requests)


async def test_freebusy_errors_are_raised() -> None:
    http = FakeGoogleHttp()
    store = google_calendar(http)
    original: Callable[..., Any] = http._calendar

    def broken(method: str, path: str, query: dict[str, str], payload: Any) -> dict[str, Any]:
        if path.endswith("freeBusy"):
            return {"calendars": {store.calendar_id: {"errors": [{"reason": "notFound"}]}}}
        return original(method, path, query, payload)

    http._calendar = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="notFound"):
        await store.find_free_slots(DAY, windows=WINDOWS, duration=timedelta(minutes=20), tz=IST)


def test_column_letters() -> None:
    assert [column_letter(i) for i in (0, 25, 26, 27, 51, 52, 701, 702)] == [
        "A",
        "Z",
        "AA",
        "AB",
        "AZ",
        "BA",
        "ZZ",
        "AAA",
    ]
    with pytest.raises(ValueError, match=">= 0"):
        column_letter(-1)


def test_google_settings_from_env() -> None:
    loaded = GoogleSettings.from_env(
        {"GOOGLE_APPLICATION_CREDENTIALS": "/secrets/sa.json"}, spreadsheet_id="abc"
    )
    assert loaded.service_account_file == "/secrets/sa.json"
    assert loaded.spreadsheet_id == "abc"
    inline = GoogleSettings.from_env(
        {
            "KARYA_GOOGLE_SERVICE_ACCOUNT_JSON": '{"private_key": "PRIVATE-KEY-XYZ"}',
            "KARYA_GOOGLE_CALENDAR_ID": "cal@x",
        }
    )
    assert inline.calendar_id == "cal@x"
    assert "PRIVATE-KEY-XYZ" not in repr(inline)
    with pytest.raises(GoogleConfigError, match="GOOGLE_APPLICATION_CREDENTIALS"):
        GoogleSettings.from_env({})
    with pytest.raises(GoogleConfigError):
        GoogleSheetsStore.from_settings(GoogleSettings(service_account_file="x"))
    with pytest.raises(GoogleConfigError):
        GoogleCalendarStore.from_settings(GoogleSettings(service_account_file="x"))
