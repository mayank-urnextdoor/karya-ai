"""The real_estate pack end to end through the real engine with scripted model turns."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.demo import load_demo, run_demo
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.packs.real_estate.language import detect_language
from karya.packs.real_estate.tools import format_inr
from karya.profile import load_config
from karya.scheduler import Scheduler
from karya.storage import Database

PACK = get_pack("real_estate")
ARJUN = Contact(phone="+919000000301", name="Arjun")
ROHIT = Contact(phone="+919000000302", name="Rohit")
MALLORY = Contact(phone="+919000000666", name="Mallory")
KAVITA = "+919000000311"
MON_10AM = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)


def test_pack_is_discoverable() -> None:
    assert "real_estate" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "real_estate.enquiry",
        "real_estate.site_visits",
        "real_estate.visit_reminders",
        "real_estate.nurture",
    ]
    defaults = [w for w in PACK.workflows if getattr(w.trigger, "default", False)]
    assert [w.name for w in defaults] == ["enquiry"]


def test_sends_need_approval_except_reminders() -> None:
    tools = {t.name: t for t in PACK.tools}
    for wf in PACK.workflows:
        if wf.name == "visit_reminders":
            assert wf.approval.auto_approve == frozenset({"send_message"})
            continue
        assert not wf.approval.auto_approve, wf.name
        for name in wf.tools:
            if name in tools:
                assert tools[name].risk in ("read", "write"), name


# ------------------------------------------------------------------------- demos
async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "route -> real_estate.enquiry (keyword)" in text
    assert "MahaRERA reg. no. P00000000101 (sample) (https://maharera.maharashtra.gov.in)" in text
    assert "tool escalate_to_owner" in text and "approval #1 pending" in text
    assert "Please have your own lawyer review them" in text  # broker's edited reply
    assert "route -> real_estate.site_visits (keyword)" in text
    assert "tool book_site_visit" in text
    assert "scheduler fired real_estate.nurture -> completed" in text
    # the nurture message to the older lead is in her language (Hinglish) with RERA line
    assert "Approval #2 needed (real_estate.nurture)" in text
    assert "Namaste Kavita ji" in text and "P00000000102 (sample)" in text
    assert '"status": "deferred"' in text  # approved at 21:40, inside quiet hours
    assert "scheduler fired real_estate.visit_reminders -> completed" in text
    assert "reminder of your site visit tomorrow, Sat 12 Dec at 11:00 AM" in text
    to_kavita = [s for s in result.sent if s.contact.phone == KAVITA]
    assert len(to_kavita) == 1
    leads = await result.engine.connectors.sheets.find_rows("leads", phone=ARJUN.phone)
    assert leads[0].values["status"] == "visit_booked"
    assert leads[0].values["follow_up_consent"] == "yes"
    assert leads[0].values["language"] == "en"
    kavita = await result.engine.connectors.sheets.find_rows("leads", phone=KAVITA)
    assert kavita[0].values["nudges_sent"] == "1"


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    assert "approval #1 -> rejected" in text
    to_rohit = [s.message.text for s in result.sent if s.contact.phone == ROHIT.phone]
    assert not any("Main owner se baat karke" in t for t in to_rohit)  # rejected draft
    assert "consent: opt_out" in text
    assert "Namaste Rohit ji, kal Sun 13 Dec ko 12:00 PM baje aapki site visit hai" in text
    lead = (await result.engine.connectors.sheets.find_rows("leads", phone=ROHIT.phone))[0]
    assert lead.values["language"] == "hinglish"
    assert lead.values["follow_up_consent"] == "yes"
    # after "band karo" the final nurture run proposes nothing for Rohit
    nurture_for_rohit = [
        a
        for a in result.engine.db.approvals.list_all()
        if a.workflow == "real_estate.nurture" and a.proposed_input.get("phone") == ROHIT.phone
    ]
    assert nurture_for_rohit == []
    assert text.rstrip().endswith("scheduler fired real_estate.nurture -> completed")


# ------------------------------------------------------------- direct engine tests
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


def _last_tool_result(provider: ScriptedProvider) -> str:
    return provider.requests[-1].messages[-1].content[0].content  # type: ignore[union-attr]


def _sent(engine: Engine) -> list[Any]:
    return list(engine.connectors.get("whatsapp").sent)  # type: ignore[attr-defined]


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
    return _last_tool_result(provider)


async def _book(engine: Engine, clock: FakeClock, provider: ScriptedProvider) -> str:
    return await _call(
        engine,
        clock,
        provider,
        ARJUN,
        "site visit please",
        "book_site_visit",
        {"listing_id": "L-102", "start": "2026-12-12T11:00", "visitor_name": "Arjun Mehta"},
    )


async def test_match_listings_respects_budget_and_status_and_adds_rera() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    out = await _call(
        engine,
        clock,
        provider,
        ARJUN,
        "2bhk to buy in wakad or hinjewadi",
        "match_property_listings",
        {"deal": "sale", "budget_max_inr": 8000000, "localities": ["Hinjewadi", "Wakad"]},
    )
    # L-104 (82 lakh) is over budget, L-106 (74 lakh) is on hold
    assert '"matches": []' in out and "Do not suggest prices" in out
    out = await _call(
        engine,
        clock,
        provider,
        ARJUN,
        "2bhk to buy in wakad",
        "match_property_listings",
        {"deal": "sale", "budget_max_inr": 9000000, "localities": ["Wakad"], "bhk": 2},
    )
    assert "L-104" in out and "Rs 82 lakh" in out
    assert "MahaRERA reg. no. P00000000102 (sample) (https://maharera.maharashtra.gov.in)" in out
    assert "A00000000000 (sample)" in out


async def test_rentals_have_no_project_rera_line_and_no_owner_contact() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    out = await _call(
        engine,
        clock,
        provider,
        ROHIT,
        "2bhk rent kothrud",
        "match_property_listings",
        {"deal": "rent", "budget_max_inr": 30000, "localities": ["Kothrud"]},
    )
    assert "L-103" in out and "L-107" in out
    assert "Rs 28,000/month + Rs 90,000 deposit" in out
    assert "reg. no. P" not in out
    assert "+91" not in out  # no owner phone numbers in listing output


async def test_save_lead_creates_then_updates_own_row_and_detects_language() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    out = await _call(
        engine,
        clock,
        provider,
        ROHIT,
        "Kothrud mein 2BHK kiraye pe chahiye",
        "save_property_lead",
        {"deal": "rent", "localities": ["Kothrud"], "bhk": 2},
    )
    assert '"status": "new"' in out and "budget_max_inr" in out and "timeline" in out
    out = await _call(
        engine,
        clock,
        provider,
        ROHIT,
        "budget 30 hazaar, agle mahine",
        "save_property_lead",
        {"budget_max_inr": 30000, "timeline": "January"},
    )
    assert '"status": "qualified"' in out and '"missing": []' in out
    rows = await engine.connectors.sheets.find_rows("leads", phone=ROHIT.phone)
    assert len(rows) == 1
    lead = rows[0].values
    assert lead["lead_id"] == "LD-0004" and lead["language"] == "hinglish"
    assert lead["follow_up_consent"] == "no"  # never assumed


async def test_cannot_cancel_or_see_someone_elses_visit() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    assert '"visit_id": "apt_0001"' in await _book(engine, clock, provider)
    not_yours = await _call(
        engine,
        clock,
        provider,
        MALLORY,
        "cancel visit",
        "cancel_site_visit",
        {"visit_id": "apt_0001"},
    )
    missing = await _call(
        engine,
        clock,
        provider,
        MALLORY,
        "cancel visit",
        "cancel_site_visit",
        {"visit_id": "apt_0999"},
    )
    assert "no upcoming visit apt_0001 for this customer" in not_yours
    assert missing.replace("apt_0999", "apt_0001") == not_yours  # same error either way
    listed = await _call(engine, clock, provider, MALLORY, "my visits", "list_my_site_visits", {})
    assert ">\n[]\n<" in listed and "visit_id" not in listed
    event = await engine.connectors.calendar.get_event("apt_0001")
    assert event is not None and event.status == "confirmed"
    own = await _call(
        engine,
        clock,
        provider,
        ARJUN,
        "cancel visit",
        "cancel_site_visit",
        {"visit_id": "apt_0001"},
    )
    assert '"status": "cancelled"' in own


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"listing_id": "L-106", "start": "2026-12-12T11:00"}, "not available"),  # on hold
        ({"listing_id": "L-999", "start": "2026-12-12T11:00"}, "not available"),
        ({"listing_id": "L-102", "start": "2026-12-07T11:00"}, "too soon"),
        ({"listing_id": "L-102", "start": "2026-12-13T14:00"}, "not possible"),  # Sun closes 14:00
        ({"listing_id": "L-102", "start": "2026-12-12T11:00"}, "slot is taken"),
    ],
)
async def test_book_site_visit_validation(args: dict[str, str], error: str) -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _book(engine, clock, provider)
    out = await _call(
        engine,
        clock,
        provider,
        ROHIT,
        "site visit",
        "book_site_visit",
        {**args, "visitor_name": "Rohit Verma"},
    )
    assert error in out


async def test_visit_reminder_sent_once_in_visitor_language() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _call(
        engine,
        clock,
        provider,
        ROHIT,
        "Sunday ko visit karna hai, mera naam Rohit hai",
        "book_site_visit",
        {"listing_id": "L-103", "start": "2026-12-08T12:00", "visitor_name": "Rohit Verma"},
    )
    scheduler = Scheduler(engine, clock=clock)
    clock.set(datetime(2026, 12, 7, 13, 30, tzinfo=UTC))  # 19:00 IST
    await scheduler.tick()
    await engine.run_scheduled("real_estate.visit_reminders", clock.now())  # manual re-run
    reminders = [s.message.text for s in _sent(engine) if "site visit hai" in s.message.text]
    assert reminders == [
        "Namaste Rohit ji, kal Tue 08 Dec ko 12:00 PM baje aapki site visit hai: "
        "Sample Court 3B, Kothrud. Hamare agent wahan milenge. Time badalna ya cancel karna "
        "ho to yahin reply kijiye."
    ]


async def test_nurture_is_idempotent_needs_approval_and_respects_quiet_hours() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    clock.set(datetime(2026, 12, 7, 5, 30, tzinfo=UTC))  # 11:00 IST
    first = await engine.run_scheduled("real_estate.nurture", clock.now())
    again = await engine.run_scheduled("real_estate.nurture", clock.now())
    assert len(first.approval_ids) == 1 and again.approval_ids == []
    approval = engine.db.approvals.get(first.approval_ids[0])
    assert approval is not None and approval.tool == "send_message"
    assert approval.proposed_input["phone"] == KAVITA
    assert approval.proposed_input["text"].startswith("Namaste Kavita ji")  # her language
    assert "P00000000102 (sample)" in approval.proposed_input["text"]
    assert not [s for s in _sent(engine) if s.contact.phone == KAVITA]  # nothing yet
    # Sameer has not consented and Farah's lead is closed: never proposed
    proposed = {a.proposed_input.get("phone") for a in engine.db.approvals.list_all()}
    assert proposed == {KAVITA}
    clock.set(datetime(2026, 12, 7, 17, 0, tzinfo=UTC))  # 22:30 IST
    done = await engine.approve(approval.id)
    assert done.status == "executed" and done.result == {
        "status": "deferred",
        "reason": "quiet_hours",
    }
    assert not [s for s in _sent(engine) if s.contact.phone == KAVITA]
    clock.set(datetime(2026, 12, 8, 3, 30, tzinfo=UTC))  # 09:00 IST
    await engine.outbound.flush_outbox()
    assert len([s for s in _sent(engine) if s.contact.phone == KAVITA]) == 1


async def test_nurture_skips_opted_out_and_recently_active_leads() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    kavita = Contact(phone=KAVITA, name="Kavita")
    record = engine.db.contacts.upsert(kavita)
    engine.db.optouts.opt_out(record.id, keyword="STOP")
    clock.set(datetime(2026, 12, 7, 5, 30, tzinfo=UTC))
    result = await engine.run_scheduled("real_estate.nurture", clock.now())
    assert result.approval_ids == []
    engine.db.optouts.opt_in(record.id)
    provider.queue({"text": "Namaste ji"})
    await _say(engine, clock, kavita, "Wakad mein koi naya flat aaya kya?")  # recent contact
    result = await engine.run_scheduled("real_estate.nurture", clock.now())
    assert result.approval_ids == []


async def test_legal_and_loan_questions_are_escalated_not_answered() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "other",
                        "summary": "asks about loan eligibility",
                        "draft_reply": "You will surely get a loan",
                    },
                }
            ]
        },
        {"text": "Our broker will reply to you here."},
    )
    result = await _say(engine, clock, ARJUN, "Will I get a home loan for L-102?")
    assert result.workflow == "real_estate.enquiry"
    to_arjun = [s.message.text for s in _sent(engine) if s.contact.phone == ARJUN.phone]
    assert to_arjun == ["Our broker will reply to you here."]
    await engine.reject(result.approval_ids[0], note="will call")
    assert "You will surely get a loan" not in [s.message.text for s in _sent(engine)]
    prompt = engine._system_prompt(engine.workflows["real_estate.enquiry"])
    assert "no legal, title" in prompt and "copy its ad_text exactly" in prompt


def test_language_detection() -> None:
    assert detect_language("Kothrud mein 2BHK kiraye pe chahiye") == "hinglish"
    assert detect_language("haan bata dena") == "hinglish"
    assert detect_language("मुझे 2BHK फ्लैट चाहिए") == "hi"
    assert detect_language("Can I visit the Wakad flat on Saturday?") == "en"
    assert detect_language("ok") is None
    assert detect_language("2BHK?") is None


def test_format_inr() -> None:
    assert format_inr(34000) == "Rs 34,000"
    assert format_inr(8200000) == "Rs 82 lakh"
    assert format_inr(11500000) == "Rs 1.15 crore"
    assert format_inr(16500000) == "Rs 1.65 crore"
    assert format_inr(100000000) == "Rs 10 crore"
    assert format_inr(950) == "Rs 950"
