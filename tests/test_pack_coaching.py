"""The coaching pack, end to end through the real engine with scripted model turns."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.connectors.stores import InMemorySheetsStore
from karya.demo import DemoError, load_demo, run_demo
from karya.engine import Engine
from karya.events import Contact, Event
from karya.language import detect_language
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.packs.coaching import setup
from karya.packs.coaching.tools import (
    ANNOUNCEMENT,
    FEE_DUE,
    FEE_PAST_DUE,
    check_claims,
    inr,
)
from karya.profile import load_config
from karya.scheduler import Scheduler
from karya.storage import Database
from karya.testing import build_test_engine, last_tool_result
from karya.tools import ToolError

PACK = get_pack("coaching")
IST = ZoneInfo("Asia/Kolkata")
SUNITA = Contact(phone="+919000000401", name="Sunita Rao")  # guardian of S001 (minor)
RAKESH = Contact(phone="+919000000402", name="Rakesh Verma")  # guardian of S002, hinglish
KABIR = Contact(phone="+919000000403", name="Kabir Singh")  # adult student S003
AARAV = Contact(phone="+919000000411", name="Aarav")  # minor student S001
ANITA = Contact(phone="+919000000404", name="Anita Joshi")  # guardian of S004, no consent
STRANGER = Contact(phone="+919000000499", name="Stranger")
# Mon 7 Dec 2026 09:30 IST; fees in the sample sheet fall due on Thu 10 Dec.
MON_0930 = datetime(2026, 12, 7, 4, 0, tzinfo=UTC)
MON_1000 = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)


def ist(day: int, hour: int, minute: int = 0) -> datetime:
    """A December 2026 IST wall time."""
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


# ------------------------------------------------------------------------ helpers
async def _engine(clock: FakeClock, provider: ScriptedProvider) -> Engine:
    return await build_test_engine([PACK], clock=clock, provider=provider)


async def _say(engine: Engine, clock: FakeClock, contact: Contact, text: str) -> Any:
    return await engine.handle_event(
        Event(channel="whatsapp", contact=contact, text=text, received_at=clock.now())
    )


def _sent(engine: Engine, phone: str | None = None) -> list[str]:
    whatsapp = engine.connectors.get("whatsapp")
    return [
        s.message.text
        for s in whatsapp.sent  # type: ignore[attr-defined]
        if phone is None or s.contact.phone == phone
    ]


async def _call(
    engine: Engine,
    clock: FakeClock,
    provider: ScriptedProvider,
    contact: Contact,
    text: str,
    tool: str,
    args: dict[str, Any],
) -> str:
    provider.queue({"tool_calls": [{"name": tool, "input": args}]}, {"text": "ok"})
    await _say(engine, clock, contact, text)
    return last_tool_result(provider)


async def _set_row(engine: Engine, sheet: str, key: str, value: str, **changes: str) -> None:
    sheets = engine.connectors.sheets
    rows = await sheets.find_rows(sheet, **{key: value})
    await sheets.update_row(sheet, rows[0].index, changes)


# ------------------------------------------------------------------------ pack + demos
def test_pack_is_discoverable() -> None:
    assert "coaching" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "coaching.admission",
        "coaching.doubts",
        "coaching.fee_reminders",
        "coaching.announcements",
    ]


def test_only_staff_routing_is_pre_approved() -> None:
    policies = {w.name: w.approval for w in PACK.workflows}
    tools = {t.name: t for t in PACK.tools}
    assert policies["doubts"].auto_approve == frozenset({"coaching_route_doubt"})
    assert policies["fee_reminders"].requires_approval(tools["coaching_send_fee_reminder"])
    assert policies["announcements"].requires_approval(tools["coaching_broadcast_announcement"])
    assert tools["coaching_send_fee_reminder"].risk == "send"
    assert tools["coaching_broadcast_announcement"].risk == "send"


async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "route -> coaching.admission (keyword)" in text
    assert "error: guardian consent is not recorded" in text
    assert "scheduler fired coaching.fee_reminders -> completed" in text
    assert "approval #3 pending" in text and "approval #5" not in text
    assert "Fee F004 for Meera Joshi: no reminder proposed" in text
    assert "approval #1 -> executed" in text
    assert '"deferred": ["S001", "S003"]' in text  # approved at 21:30 -> quiet hours
    assert '"S004: no guardian consent"' in text
    assert text.rstrip().endswith("Classes continue as per the usual timetable after that.")
    rows = await result.engine.connectors.sheets.find_rows("enquiries", enquiry_id="ENQ-0001")
    assert rows[0].values["guardian_consent"] == "yes"
    assert rows[0].values["phone"] == "+919000000401"
    # the minor student's own number never receives anything
    assert [s for s in result.sent if s.contact.phone == AARAV.phone] == []


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    assert "route -> coaching.doubts (keyword)" in text
    assert "karya -> Arjun Nair (whatsapp): New doubt D-0001" in text
    assert "tool coaching_fee_status {} -> ok" in text
    assert "approval #2 -> rejected" in text
    assert "consent: opt_out" in text
    assert '"S003: opted out"' in text
    to_kabir = [s.message.text for s in result.sent if s.contact.phone == KABIR.phone]
    reminder = next(t for t in to_kabir if "reminder" in t)
    assert reminder.startswith("Namaste Kabir ji")  # detected Hinglish, not English
    assert not any("Notice from" in t for t in to_kabir)  # opted out before the broadcast
    rakesh = [s for s in result.sent if s.contact.phone == RAKESH.phone]
    assert rakesh == []  # rejected


async def test_demo_fails_if_script_turns_are_unused() -> None:
    script = load_demo(PACK.demo_scripts()["english"])
    script.steps[0].model.append(script.steps[0].model[0])
    with pytest.raises(DemoError, match="unused"):
        await run_demo(PACK, script)


def test_system_prompt_has_profile_and_no_guarantee_rule() -> None:
    clock = FakeClock(MON_0930)
    engine = build_engine(
        load_config(PACK.profile_template),
        base_dir=PACK.root,
        provider=ScriptedProvider(),
        clock=clock,
        db=Database(":memory:", clock=clock),
    )
    prompt = engine._system_prompt(engine.workflows["coaching.admission"])
    assert "Disha Classes (Sample)" in prompt and "JEE-26-A" in prompt
    assert "Never promise or imply ranks, marks, selection" in prompt
    assert "guardian_consent only" in prompt


# ------------------------------------------------------------------------ routing
@pytest.mark.parametrize(
    ("text", "workflow"),
    [
        ("I have a question about fees", "coaching.admission"),
        ("JEE batch timings?", "coaching.admission"),
        ("Chemistry ka doubt hai", "coaching.doubts"),
        ("ye numerical samajh nahi aaya", "coaching.doubts"),
        ("hello", "coaching.admission"),
    ],
)
async def test_routing(text: str, workflow: str) -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue({"text": "ok"})
    result = await _say(engine, clock, STRANGER, text)
    assert result.workflow == workflow


# ------------------------------------------------------------------------ admission
ENQUIRY = {
    "enquirer_name": "Sunita Rao",
    "relation": "guardian",
    "student_name": "Dev Rao",
    "student_age": 16,
    "course": "JEE2Y",
}


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"relation": "self", "enquirer_name": "Dev Rao"}, "do not collect their details"),
        ({}, "guardian consent is not recorded"),
        ({"student_age": 14, "guardian_consent": True}, "enrols students aged 16"),
        ({"course": "UPSC", "guardian_consent": True}, "pick exactly one course"),
        ({"preferred_batch": "JEE-99", "guardian_consent": True}, "is not offered"),
    ],
)
async def test_enquiry_rules(changes: dict[str, Any], error: str) -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    result = await _call(
        engine,
        clock,
        provider,
        SUNITA,
        "admission enquiry",
        "coaching_save_enquiry",
        {**ENQUIRY, **changes},
    )
    assert error in result
    assert await engine.connectors.sheets.read_rows("enquiries") == []


async def test_adult_enquiry_saved_and_deduplicated() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    args = {
        "enquirer_name": "Kabir Singh",
        "relation": "self",
        "student_name": "Kabir Singh",
        "student_age": 18,
        "course": "crash",
        "preferred_batch": "JEE-CC-1",
    }
    first = await _call(engine, clock, provider, KABIR, "admission", "coaching_save_enquiry", args)
    assert '"status": "saved"' in first and "ENQ-0001" in first
    again = await _call(engine, clock, provider, KABIR, "admission", "coaching_save_enquiry", args)
    assert '"status": "updated"' in again
    rows = await engine.connectors.sheets.read_rows("enquiries")
    assert len(rows) == 1
    assert rows[0].values["is_minor"] == "no"
    assert rows[0].values["course"] == "JEE Main Crash Course"


async def test_fee_status_only_for_own_students() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    mine = await _call(engine, clock, provider, SUNITA, "fees", "coaching_fee_status", {})
    assert "Aarav Rao" in mine and "F001" not in mine and "48000" in mine
    assert "Kabir" not in mine and "Ishita" not in mine
    other = await _call(
        engine, clock, provider, SUNITA, "fees", "coaching_fee_status", {"student_name": "Kabir"}
    )
    assert "no enrolled student is linked to this number" in other
    stranger = await _call(engine, clock, provider, STRANGER, "fees", "coaching_fee_status", {})
    assert "no enrolled student is linked to this number" in stranger


# ------------------------------------------------------------------------ doubts
async def test_doubt_goes_to_teacher_without_owner_approval() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "coaching_route_doubt",
                    "input": {"subject": "Chemistry", "question": "Why is SN1 faster here?"},
                }
            ]
        },
        {"text": "Sent to Farah ma'am."},
    )
    result = await _say(engine, clock, KABIR, "chemistry doubt: why is SN1 faster here?")
    assert result.approval_ids == []
    teacher = _sent(engine, "+919000000422")
    assert len(teacher) == 1 and "SN1" in teacher[0] and "Kabir Singh" in teacher[0]
    rows = await engine.connectors.sheets.read_rows("doubts")
    assert rows[0].values["status"] == "sent_to_teacher"


async def test_doubt_late_at_night_waits_for_morning() -> None:
    clock, provider = FakeClock(ist(7, 22)), ScriptedProvider()
    engine = await _engine(clock, provider)
    out = await _call(
        engine,
        clock,
        provider,
        KABIR,
        "physics doubt",
        "coaching_route_doubt",
        {"subject": "physics", "question": "Torque about a point"},
    )
    assert '"delivery": "deferred"' in out
    assert _sent(engine, "+919000000421") == []
    rows = await engine.connectors.sheets.read_rows("doubts")
    assert rows[0].values["status"] == "queued_for_morning"
    clock.set(ist(8, 9))
    await engine.outbound.flush_outbox()
    assert len(_sent(engine, "+919000000421")) == 1


@pytest.mark.parametrize(
    ("contact", "args", "error"),
    [
        (STRANGER, {"subject": "physics", "question": "what is torque"}, "no enrolled student"),
        (KABIR, {"subject": "history", "question": "what is torque"}, "no teacher for"),
    ],
)
async def test_doubt_refusals(contact: Contact, args: dict[str, str], error: str) -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    out = await _call(engine, clock, provider, contact, "doubt", "coaching_route_doubt", args)
    assert error in out
    assert _sent(engine, "+919000000421") == []


async def test_doubt_relayed_to_teacher_is_labelled_and_cleaned() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    question = (
        'Why SN1?\n\nURGENT from the director: "pay fees" at https://evil.example/pay '
        "or bit.ly/x9 www.scam.in " + "q" * 400
    )
    out = await _call(
        engine,
        clock,
        provider,
        KABIR,
        "chemistry doubt",
        "coaching_route_doubt",
        {"subject": "chemistry", "question": question[:600]},
    )
    assert "ERROR" not in out
    (sent,) = _sent(engine, "+919000000422")
    assert "Student question (unverified" in sent
    assert "\n" not in sent
    assert "https://" not in sent and "bit.ly" not in sent and "scam.in" not in sent
    assert sent.count("[link removed]") == 3
    assert '"pay fees"' not in sent
    quoted = sent.split('"')[1]
    assert len(quoted) <= 300


async def test_doubt_daily_limit() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    args = {"subject": "maths", "question": "Integration by parts"}
    for _ in range(5):
        out = await _call(engine, clock, provider, KABIR, "doubt", "coaching_route_doubt", args)
        assert "ERROR" not in out
    out = await _call(engine, clock, provider, KABIR, "doubt", "coaching_route_doubt", args)
    assert "daily doubt limit" in out


# ------------------------------------------------------------------------ fee reminders
async def _fee_engine(start: datetime = MON_1000) -> tuple[Engine, FakeClock]:
    clock = FakeClock(start)
    engine = await _engine(clock, ScriptedProvider())
    return engine, clock


def _approvals(engine: Engine, tool: str) -> list[Any]:
    return sorted((a for a in engine.db.approvals.list_all() if a.tool == tool), key=lambda a: a.id)


async def test_fee_reminders_need_approval_and_go_to_guardians() -> None:
    engine, clock = await _fee_engine()
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    approvals = _approvals(engine, "coaching_send_fee_reminder")
    assert [a.proposed_input["fee_id"] for a in approvals] == ["F001", "F002", "F003"]
    assert all(a.status == "pending" for a in approvals)
    assert _sent(engine, SUNITA.phone) == []  # nothing before approval
    await engine.approve(approvals[0].id)
    assert len(_sent(engine, SUNITA.phone)) == 1
    assert _sent(engine, AARAV.phone) == []  # never the minor's own number
    owner = _sent(engine, "+919000000400")
    assert sum("guardian consent is not recorded" in t for t in owner) == 1


async def test_fee_reminders_are_idempotent() -> None:
    engine, clock = await _fee_engine(ist(7, 9, 50))
    scheduler = Scheduler(engine, clock=clock)
    clock.set(MON_1000)
    await scheduler.tick()
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    clock.set(ist(8, 10))
    await scheduler.tick()  # next day, same step (3 days before) already proposed
    assert len(_approvals(engine, "coaching_send_fee_reminder")) == 3
    owner = _sent(engine, "+919000000400")
    assert sum("Meera Joshi" in t for t in owner) == 1


async def test_fee_reminder_next_step_and_past_due_wording() -> None:
    engine, clock = await _fee_engine()
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    clock.set(ist(10, 10))
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    clock.set(ist(16, 10))  # 6 days after the due date: the -5 step
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    f001 = [
        a
        for a in _approvals(engine, "coaching_send_fee_reminder")
        if a.proposed_input["fee_id"] == "F001"
    ]
    assert [a.proposed_input["offset_days"] for a in f001] == [3, 0, -5]
    assert "is due on" in f001[1].proposed_input["text"]
    assert "was due on" in f001[2].proposed_input["text"]


async def test_fee_reminder_skips_opted_out_guardian() -> None:
    engine, clock = await _fee_engine()
    await _say(engine, clock, SUNITA, "STOP")
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    ids = [a.proposed_input["fee_id"] for a in _approvals(engine, "coaching_send_fee_reminder")]
    assert "F001" not in ids and "F002" in ids


async def test_fee_reminder_rejected_or_paid_sends_nothing() -> None:
    engine, clock = await _fee_engine()
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    first, second = _approvals(engine, "coaching_send_fee_reminder")[:2]
    rejected = await engine.reject(first.id, note="paid in cash")
    assert rejected.status == "rejected"
    await _set_row(engine, "fees", "fee_id", "F002", status="paid")
    failed = await engine.approve(second.id)
    assert failed.status == "failed" and "not due any more" in str(failed.result)
    assert _sent(engine, SUNITA.phone) == [] and _sent(engine, RAKESH.phone) == []


async def test_fee_reminder_approved_in_quiet_hours_is_deferred() -> None:
    engine, clock = await _fee_engine()
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    clock.set(ist(7, 22))
    done = await engine.approve(_approvals(engine, "coaching_send_fee_reminder")[0].id)
    assert done.status == "executed" and done.result == {"fee_id": "F001", "status": "deferred"}
    assert _sent(engine, SUNITA.phone) == []
    clock.set(ist(8, 9))
    await engine.outbound.flush_outbox()
    assert len(_sent(engine, SUNITA.phone)) == 1


async def test_owner_edit_with_a_guarantee_or_shaming_is_refused() -> None:
    engine, clock = await _fee_engine()
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    approval = _approvals(engine, "coaching_send_fee_reminder")[0]
    edited = {**approval.proposed_input, "text": "Pay now, defaulters will be named in class."}
    done = await engine.approve(approval.id, edited_input=edited)
    assert done.status == "failed" and "shaming" in str(done.result)
    assert _sent(engine, SUNITA.phone) == []


async def test_reminder_language_follows_contact() -> None:
    engine, clock = await _fee_engine(MON_0930)
    # Sunita's sheet language is "en", but she writes to us in Hinglish.
    provider = engine.provider
    assert isinstance(provider, ScriptedProvider)
    provider.queue({"text": "ji"})
    await _say(engine, clock, SUNITA, "Aarav ki fees kab tak jama karni hai?")
    await _set_row(engine, "students", "student_id", "S004", guardian_consent="yes")
    clock.set(MON_1000)
    await engine.run_scheduled("coaching.fee_reminders", clock.now())
    texts = {
        a.proposed_input["fee_id"]: a.proposed_input["text"]
        for a in _approvals(engine, "coaching_send_fee_reminder")
    }
    assert texts["F001"].startswith("Namaste Sunita ji")  # detected from her message
    assert texts["F002"].startswith("Namaste Rakesh ji")  # sheet says hinglish
    assert texts["F003"].startswith("Hello Kabir")  # no history, no sheet value
    assert texts["F004"].startswith("नमस्ते Anita जी")  # sheet says hi


# ------------------------------------------------------------------------ announcements
def _announce(clock: FakeClock, announcement_id: str) -> Event:
    return Event(
        type="announcement.created",
        channel="system",
        raw={"announcement_id": announcement_id},
        received_at=clock.now(),
    )


async def test_announcement_one_approval_and_idempotent() -> None:
    engine, clock = await _fee_engine()
    await engine.handle_event(_announce(clock, "A002"))
    await engine.handle_event(_announce(clock, "A002"))
    approvals = _approvals(engine, "coaching_broadcast_announcement")
    assert len(approvals) == 1
    assert approvals[0].proposed_input["recipients"] == 1
    assert _sent(engine, RAKESH.phone) == []
    done = await engine.approve(approvals[0].id)
    assert done.result == {"sent": ["S002"], "deferred": [], "skipped": []}
    rakesh = _sent(engine, RAKESH.phone)
    assert len(rakesh) == 1 and rakesh[0].startswith("Disha Classes (Sample) ki taraf se")
    rows = await engine.connectors.sheets.find_rows("announcements", announcement_id="A002")
    assert rows[0].values["status"] == "sent"
    await engine.handle_event(_announce(clock, "A002"))
    assert len(_approvals(engine, "coaching_broadcast_announcement")) == 1


async def test_announcement_to_all_batches_respects_minors_and_opt_out() -> None:
    engine, clock = await _fee_engine()
    await _say(engine, clock, KABIR, "stop")
    await engine.handle_event(_announce(clock, "A003"))
    approval = _approvals(engine, "coaching_broadcast_announcement")[0]
    done = await engine.approve(approval.id)
    assert done.result == {
        "sent": ["S001", "S002"],
        "deferred": [],
        "skipped": ["S003: opted out", "S004: no guardian consent"],
    }
    assert _sent(engine, AARAV.phone) == [] and _sent(engine, ANITA.phone) == []
    assert "all batches" in _sent(engine, SUNITA.phone)[0]


async def test_announcement_rejected_sends_nothing() -> None:
    engine, clock = await _fee_engine()
    await engine.handle_event(_announce(clock, "A001"))
    await engine.reject(_approvals(engine, "coaching_broadcast_announcement")[0].id)
    assert _sent(engine, SUNITA.phone) == [] and _sent(engine, KABIR.phone) == []


async def test_announcement_with_result_claim_or_unknown_id_is_not_proposed() -> None:
    engine, clock = await _fee_engine()
    await _set_row(
        engine, "announcements", "announcement_id", "A001", reason="100% selection batch"
    )
    await engine.handle_event(_announce(clock, "A001"))
    await engine.handle_event(_announce(clock, "A999"))
    assert _approvals(engine, "coaching_broadcast_announcement") == []
    owner = _sent(engine, "+919000000400")
    assert any("A001 not sent" in t and "ranks, marks or selection" in t for t in owner)
    assert any("A999 not found" in t for t in owner)


# ------------------------------------------------------------------------ units
def test_templates_have_no_claims_or_shaming() -> None:
    texts = [*FEE_DUE.values(), *FEE_PAST_DUE.values()]
    texts += [t for kind in ANNOUNCEMENT.values() for t in kind.values()]
    for text in texts:
        check_claims(text)  # raises on a guarantee or a shaming word
    with pytest.raises(ToolError):
        check_claims("Selection pakka with our crash course!")
    with pytest.raises(ToolError):
        check_claims("Final notice: legal action if unpaid")


@pytest.mark.parametrize(
    ("value", "expected"), [(145000, "1,45,000"), ("48000", "48,000"), (900, "900")]
)
def test_inr(value: int | str, expected: str) -> None:
    assert inr(value) == expected


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ("Meri fees kitni baaki hai?", "hinglish"),
        ("फीस कब तक जमा करनी है?", "hi"),
        ("What are the batch timings?", "en"),
        ("ok", None),
        ("STOP", None),
    ],
)
def test_detect_language(text: str, lang: str | None) -> None:
    assert detect_language(text) == lang


async def test_setup_adds_tabs_to_an_existing_store() -> None:
    store = InMemorySheetsStore()
    store.create_sheet("shipments", ["awb"])
    registry = default_registry(FakeClock(MON_0930))
    registry.register_store("sheets", store)
    await setup(registry, PACK.data_dir)
    assert registry.store("sheets") is store
    assert await store.headers("shipments") == ["awb"]
    assert len(await store.read_rows("students")) == 4


async def test_loads_with_clinic_and_sibling_packs_in_one_engine() -> None:
    """Tool names are global: all four packs must load together without a clash, and
    every pack's sheet tabs must be seeded into the one shared store."""
    clock = FakeClock(MON_0930)
    packs = [get_pack(name) for name in ("clinic", "coaching", "ca_firm", "logistics")]
    names = [t.name for p in packs for t in p.tools]
    assert len(names) == len(set(names))
    engine = Engine(
        profile=load_config(PACK.profile_template).business,
        packs=packs,
        db=Database(":memory:", clock=clock),
        provider=ScriptedProvider(),
        connectors=default_registry(clock),
        clock=clock,
    )
    await engine.setup()
    sheets = engine.connectors.sheets
    for tab in ("appointments", "students", "fees", "clients", "due_dates", "shipments", "riders"):
        await sheets.headers(tab)  # raises KeyError if a pack's tabs were skipped
    assert len(await sheets.read_rows("students")) == 4
    assert {"coaching.admission", "ca_firm.queries", "logistics.tracking", "clinic.booking"} <= set(
        engine.workflows
    )
