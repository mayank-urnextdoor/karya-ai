from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from karya.connectors import (
    CalendarEventUpdate,
    CalendarStore,
    Connector,
    ConnectorRegistry,
    FakeWhatsAppConnector,
    InMemoryCalendarStore,
    InMemorySheetsStore,
    NewCalendarEvent,
    SheetsStore,
    compute_free_slots,
)
from karya.events import Contact, Event
from karya.profile import TimeWindow

IST = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 12, 8)
WINDOWS = [TimeWindow.parse("10:00-11:00"), TimeWindow.parse("17:00-18:00")]


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 8, hour, minute, tzinfo=IST)


def test_compute_free_slots_skips_busy_and_past() -> None:
    slots = compute_free_slots(
        DAY,
        windows=WINDOWS,
        duration=timedelta(minutes=20),
        tz=IST,
        busy=[(at(10, 20), at(10, 40))],
        not_before=at(10, 0),
    )
    assert [f"{s.start:%H:%M}" for s in slots] == ["10:00", "10:40", "17:00", "17:20", "17:40"]


def test_compute_free_slots_partial_overlap_and_validation() -> None:
    slots = compute_free_slots(
        DAY,
        windows=WINDOWS[:1],
        duration=timedelta(minutes=30),
        tz=IST,
        busy=[(at(10, 10), at(10, 15))],
        step=timedelta(minutes=15),
    )
    assert [f"{s.start:%H:%M}" for s in slots] == ["10:15", "10:30"]
    with pytest.raises(ValueError, match="positive"):
        compute_free_slots(DAY, windows=WINDOWS, duration=timedelta(0), tz=IST, busy=[])


async def test_in_memory_calendar_crud_and_slots() -> None:
    cal = InMemoryCalendarStore()
    assert isinstance(cal, CalendarStore)
    event = await cal.create_event(
        NewCalendarEvent(title="A", start=at(10), end=at(10, 20), attendee_phone="+911")
    )
    assert event.id == "apt_0001"
    slots = await cal.find_free_slots(
        DAY, windows=WINDOWS[:1], duration=timedelta(minutes=20), tz=IST
    )
    assert [f"{s.start:%H:%M}" for s in slots] == ["10:20", "10:40"]
    await cal.update_event(event.id, CalendarEventUpdate(status="cancelled"))
    assert await cal.list_events(at(0), at(23)) == []
    assert len(await cal.list_events(at(0), at(23), include_cancelled=True)) == 1
    with pytest.raises(KeyError):
        await cal.update_event("nope", CalendarEventUpdate(title="x"))
    with pytest.raises(ValueError, match="end after"):
        await cal.create_event(NewCalendarEvent(title="bad", start=at(11), end=at(10)))


async def test_in_memory_sheets(tmp_path: Path) -> None:
    csv_file = tmp_path / "orders.csv"
    csv_file.write_text("id,name,status\n1,Asha,new\n2,Ravi,done\n", encoding="utf-8")
    sheets = InMemorySheetsStore()
    assert isinstance(sheets, SheetsStore)
    sheets.load_csv("orders", csv_file)
    assert await sheets.headers("orders") == ["id", "name", "status"]
    row = await sheets.append_row("orders", {"id": "3", "name": "Meena"})
    assert row.index == 2 and row.values["status"] == ""
    found = await sheets.find_rows("orders", name="ASHA")
    assert [r.index for r in found] == [0]
    updated = await sheets.update_row("orders", 0, {"status": "done"})
    assert updated.values["status"] == "done"
    with pytest.raises(KeyError, match="unknown columns"):
        await sheets.append_row("orders", {"nope": "x"})
    with pytest.raises(IndexError):
        await sheets.update_row("orders", 9, {"status": "x"})
    with pytest.raises(KeyError):
        await sheets.read_rows("missing")


async def test_fake_connector_contract() -> None:
    received: list[Event] = []

    async def sink(event: Event) -> None:
        received.append(event)

    whatsapp = FakeWhatsAppConnector()
    assert isinstance(whatsapp, Connector)
    with pytest.raises(RuntimeError, match="not been started"):
        await whatsapp.receive(Contact(phone="+911"), "hi")
    await whatsapp.start(sink)
    await whatsapp.receive(Contact(phone="+911"), "hi")
    assert received[0].channel == "whatsapp" and received[0].thread_id == "whatsapp:phone:+911"
    from karya.connectors import OutboundMessage

    receipt = await whatsapp.send(Contact(phone="+911"), OutboundMessage(text="yo"))
    assert receipt.ok and whatsapp.texts_to(Contact(phone="+911")) == ["yo"]


def test_registry_errors() -> None:
    registry = ConnectorRegistry()
    registry.register(FakeWhatsAppConnector())
    with pytest.raises(ValueError, match="already"):
        registry.register(FakeWhatsAppConnector())
    with pytest.raises(KeyError, match="no connector"):
        registry.get("email")
    with pytest.raises(KeyError, match="no store"):
        _ = registry.calendar
    registry.register_store("calendar", object())
    with pytest.raises(TypeError, match="CalendarStore"):
        _ = registry.calendar
