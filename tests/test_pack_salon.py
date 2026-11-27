"""The salon pack, end to end through the real engine with scripted model turns."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.demo import load_demo, run_demo
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.profile import LLMSettings, load_config
from karya.scheduler import Scheduler
from karya.storage import Database

PACK = get_pack("salon")
KARAN = Contact(phone="+919000000401", name="Karan")
MALLORY = Contact(phone="+919000000666", name="Mallory")
POOJA = Contact(phone="+919000000451", name="Pooja")
ROHIT = Contact(phone="+919000000452", name="Rohit")
IST = ZoneInfo("Asia/Kolkata")
TUE_1030 = datetime(2026, 12, 8, 5, 0, tzinfo=UTC)  # Tuesday 10:30 IST


def _ist(day: int, hour: int, minute: int = 0) -> datetime:
    """A December 2026 local (IST) time."""
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


# ------------------------------------------------------------------------- helpers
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


def _call(name: str, **args: Any) -> dict[str, Any]:
    return {"tool_calls": [{"name": name, "input": args}]}


def _tool_results(provider: ScriptedProvider) -> list[str]:
    seen: list[str] = []
    for request in provider.requests:
        for block in request.messages[-1].content:
            content = getattr(block, "content", None)
            if isinstance(content, str):
                if content.startswith("<tool_output"):
                    content = content.split("\n", 1)[1].rsplit("\n", 1)[0]
                seen.append(content)
    return seen


def _to(engine: Engine, contact: Contact) -> list[str]:
    whatsapp = engine.connectors.get("whatsapp")
    return [s.message.text for s in whatsapp.sent if s.contact.phone == contact.phone]  # type: ignore[attr-defined]


async def _book(
    engine: Engine,
    clock: FakeClock,
    provider: ScriptedProvider,
    *,
    contact: Contact = KARAN,
    start: str = "2026-12-09T18:30",
    service: str = "Haircut + beard trim",
    stylist: str = "Imran",
    text: str = "book a haircut",
) -> str:
    provider.queue(
        _call(
            "book_salon_appointment",
            start=start,
            service=service,
            stylist=stylist,
            customer_name=contact.name or "Guest",
        ),
        {"text": "Booked."},
    )
    await _say(engine, clock, contact, text)
    return _tool_results(provider)[-1]


def _pending(engine: Engine, workflow: str) -> list[Any]:
    return [a for a in engine.pending_approvals() if a.workflow == workflow]


# --------------------------------------------------------------------------- shape
def test_pack_is_discoverable() -> None:
    assert "salon" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "salon.booking",
        "salon.reminders",
        "salon.rebooking",
        "salon.review_request",
    ]
    by_name = {w.name: w for w in PACK.workflows}
    assert "send_message" in by_name["reminders"].approval.auto_approve
    assert "pre-approved" in by_name["reminders"].description
    assert not by_name["rebooking"].approval.auto_approve  # promotional: owner approves
    assert not by_name["review_request"].approval.auto_approve
    assert "escalate_to_owner" in by_name["booking"].tools
    assert "complete_salon_visit" not in by_name["booking"].tools


def test_sample_profile_is_fictional() -> None:
    config = load_config(PACK.profile_template)
    assert "(Sample data.)" in config.business.description
    assert str(config.business.owner.phone).startswith("+91900000")
    assert "example.com" in config.business.services["review_link"]


# ---------------------------------------------------------------------------- demos
async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "route -> salon.booking (keyword)" in text
    assert "tool book_salon_appointment" in text
    assert "approval #1 pending" in text and "Imran here." in text
    # rebooking: only the two opted-in, due customers; each in their own language
    assert "scheduler fired salon.rebooking -> completed" in text
    assert "Approval #2 needed (salon.rebooking): Send to Pooja Sharma: Hi Pooja ji" in text
    assert "Approval #3 needed (salon.rebooking): Send to Rohit Jain: Hi Rohit, it's been" in text
    assert "Meena" not in text and "Farhan" not in text and "Kavya" not in text
    assert '"reason": "quiet_hours", "status": "deferred"' in text
    assert "[Wed 09 Dec 09:00] karya -> Pooja Sharma (whatsapp): Hi Pooja ji" in text
    assert "approval #3 -> rejected" in text
    assert "a reminder of your Haircut + beard trim with Imran" in text
    assert "tomorrow, Wed 09 Dec at 6:30 PM" in text
    assert text.rstrip().endswith("https://example.com/review/glow-and-groom")
    rohit = [s for s in result.sent if s.contact.phone == ROHIT.phone]
    assert rohit == []
    row = (await result.engine.connectors.sheets.find_rows("customers", phone=KARAN.phone))[0]
    assert row.values["last_visit"] == "2026-12-09"
    assert row.values["last_service"] == "Haircut + beard trim"
    assert row.values["promo_opt_in"] == ""  # booking never opts anyone in


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    assert "approval #1 -> executed" in text
    assert "Hi Pooja ji, kal Thu 10 Dec, 5:00 PM pe Glow & Groom Salon mein Neha" in text
    assert "tool escalate_to_owner" in text and "Neha here." in text
    assert "consent: opt_out" in text
    assert "approval #4 -> failed" in text and "opted_out" in text
    pooja = [s.message.text for s in result.sent if s.contact.phone == POOJA.phone]
    assert not any("review" in t for t in pooja)
    # the Wed 18:00 rebooking run did not nudge Pooja again: she has a booking now
    assert len([t for t in pooja if "Agla appointment" in t]) == 1


# ------------------------------------------------------------------------- booking
async def test_slots_are_duration_aware_per_stylist() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)  # Imran busy 18:30-19:15 on Wed
    provider.queue(
        _call(
            "find_salon_slots",
            day="2026-12-09",
            service="Haircut (men)",
            part_of_day="evening",
        ),
        {"text": "options"},
    )
    await _say(engine, clock, KARAN, "haircut slots tomorrow evening?")
    found = _tool_results(provider)[-1]
    imran = found.split('"Imran": [')[1].split("]")[0]
    neha = found.split('"Neha": [')[1].split("]")[0]
    assert '"18:00"' in imran and '"18:15"' not in imran and '"18:45"' not in imran
    assert '"18:30"' in neha  # another chair is free at the same time
    assert "Ritu" not in found  # Ritu does not do men's haircuts


async def test_booking_validation() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    cases = [
        ("2026-12-09T19:00", "Haircut (men)", "Imran", "not free"),  # overlaps 18:30-19:15
        ("2026-12-10T12:00", "Haircut (men)", "Imran", "not free"),  # Imran off on Thursday
        ("2026-12-14T12:00", "Haircut (men)", "Neha", "not free"),  # Monday closed
        ("2026-12-08T10:45", "Haircut (men)", "Neha", "not free"),  # too soon
        ("2026-12-09T19:45", "Haircut (men)", "Neha", "not free"),  # would end after 20:00
        ("2026-12-09T12:00", "Beard trim", "Neha", "does not do"),
        ("2026-12-09T12:00", "Botox", "Neha", "not on the service menu"),
        ("2026-12-09T12:00", "Haircut (men)", "Salma", "no stylist"),
    ]
    for start, service, stylist, error in cases:
        result = await _book(
            engine,
            clock,
            provider,
            contact=MALLORY,
            start=start,
            service=service,
            stylist=stylist,
        )
        assert error in result, (start, service, stylist, result)
    ok = await _book(
        engine,
        clock,
        provider,
        contact=MALLORY,
        start="2026-12-09T18:30",
        service="Haircut (men)",
        stylist="Neha",
    )
    assert '"stylist": "Neha"' in ok


async def test_cannot_cancel_or_see_someone_elses_booking() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    for apt in ("apt_0001", "apt_0404"):
        provider.queue(_call("cancel_salon_booking", appointment_id=apt), {"text": "no"})
        await _say(engine, clock, MALLORY, f"cancel {apt}")
    assert _tool_results(provider)[-2:] == [
        "ERROR: no active booking apt_0001 for this customer",
        "ERROR: no active booking apt_0404 for this customer",
    ]
    provider.queue(_call("list_my_salon_bookings"), {"text": "none"})
    await _say(engine, clock, MALLORY, "my bookings")
    assert _tool_results(provider)[-1] == "[]"
    event = await engine.connectors.calendar.get_event("apt_0001")
    assert event is not None and event.status == "confirmed"
    # customers cannot complete visits (it would trigger nothing, but must not be callable)
    provider.queue(_call("complete_salon_visit", appointment_id="apt_0001"), {"text": "no"})
    await _say(engine, clock, KARAN, "mark my booking done")
    assert "not available in this workflow" in _tool_results(provider)[-1]


async def test_skin_question_is_escalated_and_draft_needs_owner() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        _call(
            "escalate_to_owner",
            category="medical",
            summary="rash after facial",
            draft_reply="Apply hydrocortisone cream twice a day",
        ),
        {"text": "I can't advise on skin conditions; the salon will reply here."},
    )
    result = await _say(engine, clock, KARAN, "I got a rash after my facial, what cream?")
    assert result.workflow == "salon.booking"
    await engine.reject(result.approval_ids[0], note="owner will call")
    assert _to(engine, KARAN) == ["I can't advise on skin conditions; the salon will reply here."]
    system = provider.requests[0].system
    assert "No skin, scalp, hair-loss or medical advice" in system


# ----------------------------------------------------------------------- reminders
async def test_reminders_once_per_booking_in_the_customers_language() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    hindi = Contact(phone="+919000000420", name="देव")
    await _book(
        engine,
        clock,
        provider,
        contact=hindi,
        start="2026-12-09T12:00",
        service="Haircut (men)",
        stylist="Neha",
        text="कल दोपहर बारह बजे बाल कटवाने हैं",
    )
    scheduler = Scheduler(engine, clock=clock)
    clock.set(_ist(8, 18))
    await scheduler.tick()
    await engine.run_scheduled("salon.reminders", clock.now())  # manual re-run
    karan = [t for t in _to(engine, KARAN) if "reminder" in t]
    assert len(karan) == 1 and karan[0].startswith("Hi Karan, a reminder")
    deva = [t for t in _to(engine, hindi) if "बुकिंग" in t]
    assert len(deva) == 1 and deva[0].startswith("नमस्ते देव जी, कल Wed 09 Dec")


async def test_reminder_respects_opt_out() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    await _say(engine, clock, KARAN, "STOP")
    clock.set(_ist(8, 18))
    await engine.run_scheduled("salon.reminders", clock.now())
    assert not [t for t in _to(engine, KARAN) if "reminder" in t]
    assert engine.pending_approvals() == []  # pre-approved, so it was attempted and blocked


# ----------------------------------------------------------------------- rebooking
async def test_rebooking_targets_only_due_opted_in_customers_once() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await engine.run_scheduled("salon.rebooking", clock.now())
    first = _pending(engine, "salon.rebooking")
    assert [a.proposed_input["phone"] for a in first] == [POOJA.phone, ROHIT.phone]
    assert "Agla appointment book karein?" in first[0].proposed_input["text"]  # stored pref
    assert "Shall we book your next visit?" in first[1].proposed_input["text"]
    assert _to(engine, POOJA) == []  # nothing goes out before the owner approves
    # same day and later days: no duplicates, even after a rejection
    await engine.reject(first[1].id)
    await engine.run_scheduled("salon.rebooking", clock.now())
    clock.set(_ist(9, 11))
    await engine.run_scheduled("salon.rebooking", clock.now())
    assert [a.id for a in _pending(engine, "salon.rebooking")] == [first[0].id]
    # Farhan (stored preference: Hindi) becomes due on 16 Dec
    clock.set(_ist(16, 11))
    await engine.run_scheduled("salon.rebooking", clock.now())
    farhan = _pending(engine, "salon.rebooking")[-1]
    assert farhan.proposed_input["phone"] == "+919000000454"
    assert farhan.proposed_input["text"].startswith("नमस्ते Farhan जी")


async def test_rebooking_skips_opted_out_and_already_booked() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _say(engine, clock, POOJA, "stop")
    await _book(engine, clock, provider, contact=ROHIT, service="Haircut (men)")
    await engine.run_scheduled("salon.rebooking", clock.now())
    assert _pending(engine, "salon.rebooking") == []


async def test_rebooking_language_follows_what_the_customer_writes() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue({"text": "Our timings are 10 to 8."})
    await _say(engine, clock, ROHIT, "bhai aaj salon kitne baje tak khula hai?")
    await engine.run_scheduled("salon.rebooking", clock.now())
    rohit = [
        a for a in _pending(engine, "salon.rebooking") if a.proposed_input["phone"] == ROHIT.phone
    ]
    assert rohit[0].proposed_input["text"].startswith("Hi Rohit ji,")  # Hinglish, not English


async def test_rebooking_nudge_waits_for_quiet_hours_and_rechecks_opt_out() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    scheduler = Scheduler(engine, clock=clock)
    clock.set(_ist(8, 11))
    await scheduler.tick()
    pooja, rohit = _pending(engine, "salon.rebooking")
    clock.set(_ist(8, 22))  # owner approves late at night
    done = await engine.approve(pooja.id)
    assert done.result == {"status": "deferred", "reason": "quiet_hours"}
    await engine.approve(rohit.id)
    assert _to(engine, POOJA) == [] and _to(engine, ROHIT) == []
    await _say(engine, clock, ROHIT, "stop")  # Rohit opts out overnight
    clock.set(_ist(9, 9, 1))
    await scheduler.tick()
    assert len(_to(engine, POOJA)) == 1
    assert [t for t in _to(engine, ROHIT) if "next visit" in t] == []


# ------------------------------------------------------------------ review request
async def test_review_request_needs_owner_and_is_idempotent() -> None:
    clock, provider = FakeClock(TUE_1030), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    clock.set(_ist(9, 19, 20))
    event = {"type": "visit.completed", "channel": "system", "raw": {"appointment_id": "apt_0001"}}
    await engine.handle_event(Event(**event))
    await engine.handle_event(Event(**event))  # duplicate webhook
    pending = _pending(engine, "salon.review_request")
    assert len(pending) == 1
    assert [t for t in _to(engine, KARAN) if "review" in t] == []
    await engine.approve(pending[0].id)
    assert _to(engine, KARAN)[-1].startswith("Thank you for visiting Glow & Groom Salon, Karan!")
    missing = await engine.handle_event(
        Event(type="visit.completed", channel="system", raw={"appointment_id": "apt_0999"})
    )
    assert missing.approval_ids == []


# ------------------------------------------------------------------------ multi-pack
async def test_restaurant_salon_and_clinic_load_together() -> None:
    clock = FakeClock(TUE_1030)
    config = load_config(PACK.profile_template)
    registry = default_registry(clock)
    engine = Engine(
        profile=config.business,
        packs=[get_pack("clinic"), get_pack("restaurant"), PACK],
        db=Database(":memory:", clock=clock),
        provider=ScriptedProvider(),
        connectors=registry,
        clock=clock,
        llm=LLMSettings(model="scripted"),
    )
    await engine.setup()
    sheets = registry.sheets
    for tab in ("appointments", "orders", "reviews", "inventory", "customers"):
        assert await sheets.headers(tab), tab
    assert len(await sheets.read_rows("customers")) == 5
