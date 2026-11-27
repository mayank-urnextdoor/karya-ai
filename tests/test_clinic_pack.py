"""The clinic reference pack, end to end through the real engine with scripted model turns."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.demo import DemoError, load_demo, run_demo
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.profile import load_config
from karya.scheduler import Scheduler
from karya.storage import Database

PACK = get_pack("clinic")
PRIYA = Contact(phone="+919000000101", name="Priya")
MALLORY = Contact(phone="+919000000666", name="Mallory")
MON_10AM = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)


def test_pack_is_discoverable() -> None:
    assert "clinic" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "clinic.booking",
        "clinic.faq",
        "clinic.reminders",
        "clinic.feedback",
    ]


async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "route -> clinic.faq (keyword)" in text
    assert "tool book_appointment" in text and "-> ok" in text
    assert "tool escalate_to_owner" in text and "approval #1 pending" in text
    assert "karya -> owner (whatsapp): Approval #1 needed" in text
    assert "Dr. Sharma here. Please rest" in text  # the doctor's edited reply was sent
    assert "scheduler fired clinic.reminders -> completed" in text
    assert "tomorrow, Tue 08 Dec at 10:20 AM" in text
    assert '"status": "deferred"' in text  # approved during quiet hours
    assert text.rstrip().endswith("Please reply with a rating from 1 to 5 and any comments.")
    engine = result.engine
    calendar = engine.connectors.calendar
    event = await calendar.get_event("apt_0001")
    assert event is not None and event.status == "completed"
    rows = await engine.connectors.sheets.find_rows("appointments", appointment_id="apt_0001")
    assert rows[0].values["status"] == "completed"
    escalation = engine.db.approvals.get(1)
    assert escalation is not None and escalation.edited


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    assert "tool list_my_appointments {} -> ok" in text
    assert "tool reschedule_appointment" in text
    assert "consent: opt_out" in text
    assert "Thu 10 Dec at 5:20 PM" in text
    assert "approval #1 -> failed" in text and "opted_out" in text
    feedback = [
        s for s in result.sent if "rating" in s.message.text and s.contact.phone == "+919000000102"
    ]
    assert feedback == []


async def test_demo_fails_if_script_turns_are_unused() -> None:
    script = load_demo(PACK.demo_scripts()["english"])
    script.steps[0].model.append(script.steps[0].model[0])
    with pytest.raises(DemoError, match="unused"):
        await run_demo(PACK, script)


# ------------------------------------------------------------------ direct engine tests
async def _engine(clock: FakeClock, provider: ScriptedProvider) -> Engine:
    config = load_config(PACK.profile_template)
    engine = build_engine(
        config,
        base_dir=PACK.root,
        provider=provider,
        clock=clock,
        db=Database(":memory:", clock=clock),
        connectors=default_registry(clock),
    )
    await engine.setup()
    return engine


async def _say(engine: Engine, clock: FakeClock, contact: Contact, text: str) -> Any:
    return await engine.handle_event(
        Event(channel="whatsapp", contact=contact, text=text, received_at=clock.now())
    )


async def _book(
    engine: Engine, clock: FakeClock, provider: ScriptedProvider, start: str = "2026-12-08T10:20"
) -> None:
    provider.queue(
        {
            "tool_calls": [
                {"name": "book_appointment", "input": {"start": start, "patient_name": "Priya S"}}
            ]
        },
        {"text": "Booked."},
    )
    await _say(engine, clock, PRIYA, "book appointment")


def _last_tool_result(provider: ScriptedProvider) -> str:
    return provider.requests[-1].messages[-1].content[0].content  # type: ignore[union-attr]


async def test_cannot_cancel_someone_elses_appointment() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    provider.queue(
        {"tool_calls": [{"name": "cancel_appointment", "input": {"appointment_id": "apt_0001"}}]},
        {"text": "I couldn't find that appointment."},
    )
    await _say(engine, clock, MALLORY, "cancel appointment apt_0001")
    assert "no active appointment apt_0001" in _last_tool_result(provider)
    event = await engine.connectors.calendar.get_event("apt_0001")
    assert event is not None and event.status == "confirmed"


async def test_booking_rejects_closed_day_clash_and_past() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    for start, error in [
        ("2026-12-13T11:00", "not open"),  # Sunday
        ("2026-12-08T10:20", "already booked"),
        ("2026-12-07T10:10", "too soon"),
        ("2026-12-08T12:50", "not open for a full appointment"),  # would end 13:10
    ]:
        provider.queue(
            {
                "tool_calls": [
                    {"name": "book_appointment", "input": {"start": start, "patient_name": "X Y"}}
                ]
            },
            {"text": "sorry"},
        )
        await _say(engine, clock, PRIYA, "book appointment")
        assert error in _last_tool_result(provider), start


async def test_find_free_slots_on_closed_day() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {"tool_calls": [{"name": "find_free_slots", "input": {"day": "2026-12-13"}}]},
        {"text": "We are closed on Sunday."},
    )
    await _say(engine, clock, PRIYA, "slots on sunday?")
    assert '"open": false' in _last_tool_result(provider)


async def test_reminders_are_sent_once_per_appointment() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    scheduler = Scheduler(engine, clock=clock)
    clock.set(datetime(2026, 12, 7, 12, 30, tzinfo=UTC))  # 18:00 IST
    await scheduler.tick()
    # simulate a second run on the same evening (e.g. manual trigger)
    await engine.run_scheduled("clinic.reminders", clock.now())
    whatsapp = engine.connectors.get("whatsapp")
    reminders = [s for s in whatsapp.sent if "reminder" in s.message.text]  # type: ignore[attr-defined]
    assert len(reminders) == 1


async def test_medical_question_never_reaches_customer_without_owner() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "medical",
                        "summary": "asks about dosage",
                        "draft_reply": "Take 2 tablets",
                    },
                }
            ]
        },
        {"text": "I've passed this to the doctor."},
    )
    result = await _say(engine, clock, PRIYA, "how many tablets should I take?")
    assert result.workflow == "clinic.faq"
    whatsapp = engine.connectors.get("whatsapp")
    to_priya = [
        s.message.text
        for s in whatsapp.sent  # type: ignore[attr-defined]
        if s.contact.phone == PRIYA.phone
    ]
    assert to_priya == ["I've passed this to the doctor."]
    await engine.reject(result.approval_ids[0], note="will call her")
    assert "Take 2 tablets" not in [s.message.text for s in whatsapp.sent]  # type: ignore[attr-defined]


def test_system_prompt_contains_profile_and_rules() -> None:
    clock = FakeClock(MON_10AM)
    config = load_config(PACK.profile_template)
    engine = build_engine(
        config,
        base_dir=PACK.root,
        provider=ScriptedProvider(),
        clock=clock,
        db=Database(":memory:", clock=clock),
    )
    prompt = engine._system_prompt(engine.workflows["clinic.booking"])
    assert "Sharma Family Clinic" in prompt and "consultation_fee_inr" in prompt
    assert "never give medical advice" in prompt
    assert "Always call find_free_slots" in prompt
    assert str(clock.now().year) not in prompt.split("business_profile")[0]  # no timestamps


async def test_reschedule_window_moves_reminder() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "reschedule_appointment",
                    "input": {"appointment_id": "apt_0001", "new_start": "2026-12-09T17:00"},
                }
            ]
        },
        {"text": "Moved."},
    )
    await _say(engine, clock, PRIYA, "reschedule please")
    event = await engine.connectors.calendar.get_event("apt_0001")
    assert event is not None
    assert engine.profile.local(event.start).strftime("%d %H:%M") == "09 17:00"
    assert event.end - event.start == timedelta(minutes=20)
