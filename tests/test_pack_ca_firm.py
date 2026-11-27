"""The ca_firm pack, end to end through the real engine with scripted model turns."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.connectors.stores import InMemorySheetsStore
from karya.demo import load_demo, run_demo
from karya.engine import Engine
from karya.events import Attachment, Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.packs.ca_firm import setup
from karya.packs.ca_firm.language import detect_language
from karya.profile import WorkflowOverride, load_config
from karya.scheduler import Scheduler
from karya.storage import Database

PACK = get_pack("ca_firm")
IST = ZoneInfo("Asia/Kolkata")
ROHAN = Contact(phone="+919000000301", name="Rohan Kulkarni")  # C001, en
IMRAN = Contact(phone="+919000000302", name="Imran Shaikh")  # C002, hinglish
STRANGER = Contact(phone="+919000000399", name="Not A Client")
MON_0930 = datetime(2026, 12, 7, 9, 30, tzinfo=IST)


def _ist(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


def test_pack_is_discoverable() -> None:
    assert "ca_firm" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "ca_firm.documents",
        "ca_firm.queries",
        "ca_firm.deadline_reminders",
        "ca_firm.invoice_followups",
    ]


def test_no_tax_due_dates_in_code() -> None:
    """Statutory dates must come from the firm's sheet, never from the package code."""
    for path in PACK.root.glob("*.py"):
        assert "2026-12-20" not in path.read_text(encoding="utf-8"), path
    due = (PACK.data_dir / "due_dates.csv").read_text(encoding="utf-8")
    rows = due.strip().splitlines()[1:]
    assert rows and all("SAMPLE DATE - verify" in r for r in rows)


async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "route -> ca_firm.documents (keyword)" in text
    assert "tool ca_note_document_submitted" in text and "-> ok" in text
    assert "Approval #1 needed (ca_firm.documents): [other]" in text
    assert "Approval #2 needed (ca_firm.queries): Mark INV-2026-014 paid" in text
    assert "your payment for invoice INV-2026-014 is now confirmed" in text
    assert "Approving confirms the date is correct" in text
    assert "INV-2026-002" in text and "please follow up personally" in text
    assert "karya -> Imran Shaikh (whatsapp): Namaste Imran ji, Mehta & Associates" in text
    assert '"status": "deferred"' in text  # invoice reminder approved during quiet hours
    assert text.rstrip().splitlines()[-1].startswith("[Mon 14 Dec 09:00] karya -> Imran Shaikh")
    sheets = result.engine.connectors.sheets
    form16 = [
        r
        for r in await sheets.find_rows("checklists", client_id="C001", item="Form 16")
        if r.values["service"] == "ITR"
    ]
    assert form16[0].values["status"] == "submitted"  # never "received" from chat
    invoice = (await sheets.find_rows("invoices", invoice_id="INV-2026-014"))[0]
    assert invoice.values["status"] == "paid"


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    assert "tool ca_engagement_status {} -> ok" in text
    assert "consent: opt_out" in text
    assert "ki due date 20 Dec 2026 hai" in text  # Hinglish proactive reminder
    assert '"skipped": ["C002: opted out"]' in text
    assert "approval #5 -> rejected" in text
    to_imran = [s.message.text for s in result.sent if s.contact.phone == IMRAN.phone]
    after_optout = to_imran[to_imran.index(next(t for t in to_imran if "unsubscribed" in t)) :]
    assert after_optout == [after_optout[0]]  # nothing after the opt-out confirmation
    assert not any("INV-2026-014" in t for t in to_imran)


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


async def _say(engine: Engine, clock: FakeClock, contact: Contact, text: str, **kw: Any) -> Any:
    return await engine.handle_event(
        Event(channel="whatsapp", contact=contact, text=text, received_at=clock.now(), **kw)
    )


def _last_tool_result(provider: ScriptedProvider) -> str:
    return provider.requests[-1].messages[-1].content[0].content  # type: ignore[union-attr]


def _sent(engine: Engine, phone: str | None = None) -> list[str]:
    whatsapp = engine.connectors.get("whatsapp")
    return [
        s.message.text
        for s in whatsapp.sent  # type: ignore[attr-defined]
        if phone is None or s.contact.phone == phone
    ]


@pytest.mark.parametrize(
    ("tool", "message"),
    [
        ("ca_document_checklist", "pending documents?"),
        ("ca_my_invoices", "invoice please"),
        ("ca_engagement_status", "itr status please"),
    ],
)
async def test_non_clients_get_nothing(tool: str, message: str) -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue({"tool_calls": [{"name": tool, "input": {}}]}, {"text": "sorry"})
    await _say(engine, clock, STRANGER, message)
    assert "not registered as a client" in _last_tool_result(provider)


async def test_client_only_sees_own_records() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {"tool_calls": [{"name": "ca_document_checklist", "input": {}}]},
        {"text": "ok"},
    )
    await _say(engine, clock, IMRAN, "documents?")
    result = _last_tool_result(provider)
    assert "Sales register" in result and "Form 16" not in result and "C001" not in result
    provider.queue({"tool_calls": [{"name": "ca_my_invoices", "input": {}}]}, {"text": "ok"})
    await _say(engine, clock, IMRAN, "invoice?")
    assert "INV-2026-011" in _last_tool_result(provider)
    assert "INV-2026-014" not in _last_tool_result(provider)


async def test_cannot_report_payment_on_someone_elses_invoice() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "ca_report_payment",
                    "input": {"invoice_id": "INV-2026-014", "amount_inr": 1, "reference": "x1"},
                }
            ]
        },
        {"text": "The team will confirm."},
    )
    result = await _say(engine, clock, IMRAN, "paid invoice INV-2026-014")
    assert result.workflow == "ca_firm.queries"
    provider.queue({"text": "NO_REPLY"})  # resume after the owner's decision
    done = await engine.approve(result.approval_ids[0])
    assert done.status == "failed" and "no invoice INV-2026-014 for this client" in str(done.result)
    invoice = (await engine.connectors.sheets.find_rows("invoices", invoice_id="INV-2026-014"))[0]
    assert invoice.values["status"] == "unpaid"


async def test_payment_report_needs_owner_and_reject_keeps_unpaid() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "ca_report_payment",
                    "input": {"invoice_id": "INV-2026-014", "amount_inr": 11800, "reference": "r9"},
                }
            ]
        },
        {"text": "The team will confirm."},
    )
    result = await _say(engine, clock, ROHAN, "I paid invoice INV-2026-014")
    assert len(result.approval_ids) == 1
    approval = engine.db.approvals.get(result.approval_ids[0])
    assert approval is not None and approval.risk == "money"
    provider.queue({"text": "Sorry, we could not match that payment yet."})
    await engine.reject(result.approval_ids[0], note="not in bank statement")
    invoice = (await engine.connectors.sheets.find_rows("invoices", invoice_id="INV-2026-014"))[0]
    assert invoice.values["status"] == "unpaid"
    assert "could not match" in _sent(engine, ROHAN.phone)[-1]


def test_money_tool_cannot_be_pre_approved() -> None:
    clock = FakeClock(MON_0930)
    config = load_config(PACK.profile_template)
    with pytest.raises(ValueError, match="ca_report_payment"):
        Engine(
            profile=config.business,
            packs=[PACK],
            db=Database(":memory:", clock=clock),
            provider=ScriptedProvider(),
            connectors=default_registry(clock),
            clock=clock,
            workflow_overrides={
                "ca_firm.queries": WorkflowOverride(auto_approve=["ca_report_payment"])
            },
        )


async def test_document_submission_records_attachment_and_validates_item() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "ca_note_document_submitted",
                    "input": {"service": "ITR", "item": "Bank interest certificates"},
                }
            ]
        },
        {"text": "Noted."},
    )
    attachment = Attachment(kind="document", url="https://files.example/abc.pdf")
    await _say(engine, clock, ROHAN, "uploaded the certificates", attachments=[attachment])
    rows = await engine.connectors.sheets.find_rows(
        "checklists", client_id="C001", item="Bank interest certificates"
    )
    assert rows[0].values["status"] == "submitted"
    assert rows[0].values["submission_ref"] == "https://files.example/abc.pdf"
    provider.queue(
        {
            "tool_calls": [
                {"name": "ca_note_document_submitted", "input": {"service": "ITR", "item": "Xyz"}}
            ]
        },
        {"text": "Which document?"},
    )
    await _say(engine, clock, ROHAN, "uploaded the documents")
    assert "no checklist item 'Xyz'" in _last_tool_result(provider)
    assert "Form 16" in _last_tool_result(provider)  # lists the valid items


async def test_tax_question_escalates_and_reject_sends_nothing() -> None:
    clock, provider = FakeClock(MON_0930), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "other",
                        "summary": "asks which regime",
                        "draft_reply": "Choose the new regime",
                    },
                }
            ]
        },
        {"text": "I've passed this to the CA."},
    )
    result = await _say(engine, clock, ROHAN, "old or new regime?")
    assert result.workflow == "ca_firm.queries"
    provider.queue({"text": "NO_REPLY"})
    await engine.reject(result.approval_ids[0], note="will call")
    assert "Choose the new regime" not in _sent(engine)


def test_system_prompt_forbids_advice() -> None:
    clock = FakeClock(MON_0930)
    engine = build_engine(
        load_config(PACK.profile_template),
        base_dir=PACK.root,
        provider=ScriptedProvider(),
        clock=clock,
        db=Database(":memory:", clock=clock),
    )
    prompt = engine._system_prompt(engine.workflows["ca_firm.queries"])
    assert "never give tax, accounting or legal advice" in prompt
    assert "Mehta & Associates (Sample)" in prompt
    assert "Do not promote the firm's services" in prompt


# ------------------------------------------------------------------ scheduled workflows
async def test_deadline_reminder_needs_approval_and_is_idempotent() -> None:
    clock, provider = FakeClock(_ist(12, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    scheduler = Scheduler(engine, clock=clock)
    clock.set(_ist(13, 10))
    await scheduler.tick()
    await engine.run_scheduled("ca_firm.deadline_reminders", _ist(13, 10))  # manual re-run
    pending = [a for a in engine.pending_approvals() if a.tool == "ca_send_deadline_reminders"]
    assert len(pending) == 1
    assert "SAMPLE DATE - verify" in pending[0].summary
    assert _sent(engine, ROHAN.phone) == []  # nothing before the owner approves
    await engine.approve(pending[0].id)
    assert len(_sent(engine, ROHAN.phone)) == 1 and len(_sent(engine, IMRAN.phone)) == 1
    assert _sent(engine, "+919000000304") == []  # no reminder consent
    await engine.run_scheduled("ca_firm.deadline_reminders", _ist(13, 10))
    assert len(
        [a for a in engine.db.approvals.list_all() if a.tool == "ca_send_deadline_reminders"]
    )
    assert len(_sent(engine, ROHAN.phone)) == 1


async def test_deadline_reminder_rejected_sends_nothing() -> None:
    clock, provider = FakeClock(_ist(13, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    clock.set(_ist(13, 10))
    result = await engine.run_scheduled("ca_firm.deadline_reminders", _ist(13, 10))
    await engine.reject(result.approval_ids[0], note="date changed")
    assert _sent(engine, ROHAN.phone) == [] and _sent(engine, IMRAN.phone) == []


async def test_deadline_reminder_refuses_if_sheet_date_changed() -> None:
    clock, provider = FakeClock(_ist(13, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    clock.set(_ist(13, 10))
    result = await engine.run_scheduled("ca_firm.deadline_reminders", _ist(13, 10))
    sheets = engine.connectors.sheets
    row = (await sheets.find_rows("due_dates", due_id="D-GSTR3B-2026-11"))[0]
    await sheets.update_row("due_dates", row.index, {"due_date": "2026-12-22"})
    done = await engine.approve(result.approval_ids[0])
    assert done.status == "failed" and "changed in the sheet" in str(done.result)
    assert _sent(engine, ROHAN.phone) == []


async def test_deadline_reminder_language_and_opt_out() -> None:
    clock, provider = FakeClock(_ist(13, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    # Rohan writes in Hinglish (sheet says "en"): his own messages win.
    provider.queue({"text": "Ji, bataiye."})
    await _say(engine, clock, ROHAN, "Mera GST ka kya scene hai, kab tak karna hai?")
    # Imran opts out: no reminder for him at all.
    await _say(engine, clock, IMRAN, "STOP")
    clock.set(_ist(13, 10))
    result = await engine.run_scheduled("ca_firm.deadline_reminders", _ist(13, 10))
    done = await engine.approve(result.approval_ids[0])
    assert done.result == {"sent": ["C001"], "deferred": [], "skipped": ["C002: opted out"]}
    assert "ki due date 20 Dec 2026 hai" in _sent(engine, ROHAN.phone)[-1]
    assert "unsubscribed" in _sent(engine, IMRAN.phone)[-1]


async def test_deadline_reminder_hindi_from_sheet_column() -> None:
    clock, provider = FakeClock(_ist(10, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    clock.set(_ist(10, 10))  # advance tax: 15 Dec minus 5 days; only C003 is engaged
    result = await engine.run_scheduled("ca_firm.deadline_reminders", _ist(10, 10))
    done = await engine.approve(result.approval_ids[0])
    assert done.result["sent"] == ["C003"]  # type: ignore[index]
    assert "नमस्ते Meera जी" in _sent(engine, "+919000000303")[-1]


async def test_invoice_followups_cadence_approval_idempotency_and_quiet_hours() -> None:
    clock, provider = FakeClock(_ist(6, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    # 1 Dec 11:00: INV-2026-011 (due 30 Nov) is 1 day overdue -> first reminder proposed
    clock.set(_ist(7, 11))
    first = await engine.run_scheduled("ca_firm.invoice_followups", _ist(1, 11))
    again = await engine.run_scheduled("ca_firm.invoice_followups", _ist(1, 11))
    assert len(first.approval_ids) == 1 and again.approval_ids == []
    approval = engine.db.approvals.get(first.approval_ids[0])
    assert approval is not None and "Namaste Imran ji" in approval.summary  # sheet: hinglish
    # 7 Dec: INV-2026-014 is 2 days overdue (step 1); INV-2026-011 is 7 days (step 7)
    second = await engine.run_scheduled("ca_firm.invoice_followups", _ist(7, 11))
    tools = [engine.db.approvals.get(i) for i in second.approval_ids]
    assert sorted(a.proposed_input["invoice_id"] for a in tools if a) == [
        "INV-2026-011",
        "INV-2026-014",
    ]
    # approved during quiet hours -> deferred, delivered in the morning
    clock.set(_ist(7, 22))
    done = await engine.approve(first.approval_ids[0])
    assert done.result == {"status": "deferred", "reminders_sent": "1"}
    assert _sent(engine, IMRAN.phone) == []
    clock.set(_ist(8, 9, 5))
    await engine.outbound.flush_outbox()
    assert "INV-2026-011" in _sent(engine, IMRAN.phone)[-1]
    # rejecting the other one sends nothing
    for approval_id in second.approval_ids:
        await engine.reject(approval_id)
    assert _sent(engine, ROHAN.phone) == []


async def test_invoice_followups_skip_opted_out_and_paid() -> None:
    clock, provider = FakeClock(_ist(7, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _say(engine, clock, IMRAN, "band karo")
    result = await engine.run_scheduled("ca_firm.invoice_followups", _ist(7, 11))
    invoices = [
        engine.db.approvals.get(i).proposed_input["invoice_id"] for i in result.approval_ids
    ]  # type: ignore[union-attr]
    assert invoices == ["INV-2026-014"]  # Imran opted out; INV-2026-009 is paid
    # a payment recorded after the proposal makes the approved reminder fail safely
    sheets = engine.connectors.sheets
    row = (await sheets.find_rows("invoices", invoice_id="INV-2026-014"))[0]
    await sheets.update_row("invoices", row.index, {"status": "paid"})
    done = await engine.approve(result.approval_ids[0])
    assert done.status == "failed" and "no longer unpaid" in str(done.result)
    assert _sent(engine, ROHAN.phone) == []


async def test_long_overdue_invoice_escalates_to_owner_once() -> None:
    clock, provider = FakeClock(_ist(7, 9)), ScriptedProvider()
    engine = await _engine(clock, provider)
    await engine.run_scheduled("ca_firm.invoice_followups", _ist(7, 11))
    await engine.run_scheduled("ca_firm.invoice_followups", _ist(8, 11))
    owner = [t for t in _sent(engine, "+919000000300") if "INV-2026-002" in t]
    assert len(owner) == 1 and "follow up personally" in owner[0]
    assert _sent(engine, "+919000000304") == []


# ------------------------------------------------------------------ setup and language
async def test_setup_adds_tabs_to_an_existing_in_memory_store() -> None:
    clock = FakeClock(MON_0930)
    registry = default_registry(clock)
    shared = InMemorySheetsStore()
    shared.create_sheet("other_pack_tab", ["a"])
    registry.register_store("sheets", shared)
    await setup(registry, PACK.data_dir)
    assert await shared.headers("other_pack_tab") == ["a"]
    assert len(await shared.read_rows("clients")) == 4
    await setup(registry, PACK.data_dir)  # idempotent
    assert len(await shared.read_rows("clients")) == 4


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ("Mera ITR file ho gaya kya?", "hinglish"),
        ("मेरा रिटर्न फाइल हुआ?", "hi"),
        ("Is my return filed yet?", "en"),
        ("ok", None),
    ],
)
def test_detect_language(text: str, lang: str | None) -> None:
    assert detect_language(text) == lang
