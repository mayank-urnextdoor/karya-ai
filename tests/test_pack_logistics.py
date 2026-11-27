"""The logistics pack, end to end through the real engine with scripted model turns."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.connectors.stores import InMemorySheetsStore
from karya.demo import load_demo, run_demo
from karya.engine import Engine, EngineResult
from karya.events import Attachment, Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.packs.logistics import setup
from karya.packs.logistics.language import detect_language
from karya.profile import load_config
from karya.scheduler import Scheduler
from karya.storage import Database

PACK = get_pack("logistics")
NEHA = Contact(phone="+919000000501", name="Neha Joshi")  # receiver of SL10001
SENDER = Contact(phone="+919000000520", name="Kavya Handicrafts")  # sender of SL10001
MALLORY = Contact(phone="+919000000599", name="Mallory")
IMRAN = Contact(phone="+919000000551", name="Imran")  # rider R01 (SL10001, SL10003, SL10008)
SURESH = Contact(phone="+919000000552", name="Suresh")  # rider R02
MON_10AM = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)


def ist(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime.fromisoformat(f"2026-12-{day:02d}T{hour:02d}:{minute:02d}:00+05:30")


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


async def _say(
    engine: Engine,
    clock: FakeClock,
    contact: Contact,
    text: str,
    attachments: list[Attachment] | None = None,
) -> EngineResult:
    return await engine.handle_event(
        Event(
            channel="whatsapp",
            contact=contact,
            text=text,
            attachments=attachments or [],
            received_at=clock.now(),
        )
    )


async def _emit(engine: Engine, clock: FakeClock, kind: str, **raw: Any) -> EngineResult:
    return await engine.handle_event(
        Event(type=kind, channel="system", raw=raw, received_at=clock.now())
    )


def _sent(engine: Engine, contact: Contact) -> list[str]:
    whatsapp = engine.connectors.get("whatsapp")
    return [s.message.text for s in whatsapp.sent if s.contact.phone == contact.phone]  # type: ignore[attr-defined]


def _owner(engine: Engine) -> list[str]:
    return _sent(engine, engine.profile.owner)


def _last_tool_result(provider: ScriptedProvider) -> str:
    return provider.requests[-1].messages[-1].content[0].content  # type: ignore[union-attr]


async def _shipment(engine: Engine, awb: str) -> dict[str, str]:
    rows = await engine.connectors.sheets.find_rows("shipments", awb=awb)
    return rows[0].values


async def _set(engine: Engine, awb: str, **changes: str) -> None:
    rows = await engine.connectors.sheets.find_rows("shipments", awb=awb)
    await engine.connectors.sheets.update_row("shipments", rows[0].index, changes)


def _call(provider: ScriptedProvider, name: str, **args: Any) -> None:
    provider.queue({"tool_calls": [{"name": name, "input": args}]}, {"text": "ok"})


# ------------------------------------------------------------------------- pack + demos
def test_pack_is_discoverable() -> None:
    assert "logistics" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "logistics.tracking",
        "logistics.reschedule",
        "logistics.delivery_exception",
        "logistics.driver_digest",
        "logistics.proof_of_delivery",
        "logistics.pod_upload",
    ]
    defaults = [w for w in PACK.workflows if getattr(w.trigger, "default", False)]
    assert [w.name for w in defaults] == ["tracking"]


async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "no shipment SL10003 linked to this phone number" in text
    assert "Rider note: Customer phone not reachable" in text  # owner only
    request = [s.message.text for s in result.sent if "could not complete" in s.message.text]
    assert request and "gate locked" not in request[0]  # never repeated to the customer
    assert (
        "tool logistics_reschedule_delivery" in text and "Redelivery booked by the receiver" in text
    )
    assert "approval #1 -> executed" in text and "Please share 2-3" in text
    assert "Good morning Imran bhai" in text  # rider digest in the rider's language
    assert "POD SL10001" in text
    assert "consent: opt_out" in text
    assert "SL10004: the receiver has opted out" in text
    assert "was not sent (run at 12:10" in text  # stale catch-up digest suppressed
    engine = result.engine
    assert (await _shipment(engine, "SL10001"))["status"] == "delivered"
    assert engine.db.approvals.get(1) is not None and engine.db.approvals.get(1).edited  # type: ignore[union-attr]


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    # The 21:15 request is held for quiet hours and delivered at 08:00, in Hinglish.
    assert "[Tue 08 Dec 08:00] karya -> Aman Verma (whatsapp): Namaste Aman ji" in text
    assert "deliver nahi ho paya" in text
    assert "SL10005 on Wed 09 Dec, 17:00-20:00" in text
    assert "route -> logistics.reschedule (thread)" in text
    assert "approval #1 -> executed" in text
    assert "Please reply with the proof-of-delivery photo" in text
    shipment = await _shipment(result.engine, "SL10005")
    assert shipment["status"] == "delivered" and shipment["attempts"] == "1"


# --------------------------------------------------------------------------- ownership
async def test_only_sender_or_receiver_can_track() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    _call(provider, "track_shipment", awb="SL10001")
    await _say(engine, clock, MALLORY, "track SL10001")
    assert "no shipment SL10001 linked to this phone number" in _last_tool_result(provider)
    _call(provider, "track_shipment", awb="SL99999")  # missing: same error
    await _say(engine, clock, MALLORY, "track SL99999")
    assert "no shipment SL99999 linked to this phone number" in _last_tool_result(provider)
    _call(provider, "track_shipment", awb="SL10001")
    await _say(engine, clock, SENDER, "track SL10001")
    result = _last_tool_result(provider)
    assert '"your_role": "sender"' in result and "+91900000050" not in result


async def test_only_the_receiver_can_reschedule() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _set(engine, "SL10001", status="delivery_failed")
    for who in (MALLORY, SENDER):
        _call(
            provider,
            "logistics_reschedule_delivery",
            awb="SL10001",
            day="2026-12-08",
            slot="10:00-13:00",
        )
        await _say(engine, clock, who, "reschedule SL10001")
        assert "no shipment SL10001 linked" in _last_tool_result(provider)
    assert (await _shipment(engine, "SL10001"))["status"] == "delivery_failed"


async def test_reschedule_validation() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _set(engine, "SL10001", status="delivery_failed")
    cases = [
        ("2026-12-08", "09:00-10:00", "unknown slot"),
        ("2026-12-20", "10:00-13:00", "at most 5 days ahead"),
        ("2026-12-06", "10:00-13:00", "in the past"),
        ("2026-12-07", "10:00-13:00", "already started today"),  # it is 10:00 now
    ]
    for day, slot, error in cases:
        _call(provider, "logistics_reschedule_delivery", awb="SL10001", day=day, slot=slot)
        await _say(engine, clock, NEHA, "reschedule please")
        assert error in _last_tool_result(provider), (day, slot)
    clock.set(ist(10, 10, 0))  # Thursday: Sunday is within the window but closed
    _call(
        provider,
        "logistics_reschedule_delivery",
        awb="SL10001",
        day="2026-12-13",
        slot="10:00-13:00",
    )
    await _say(engine, clock, NEHA, "reschedule please")
    assert "no deliveries on Sunday" in _last_tool_result(provider)
    clock.set(MON_10AM)
    _call(
        provider,
        "logistics_reschedule_delivery",
        awb="SL10002",
        day="2026-12-08",
        slot="10:00-13:00",
    )
    await _say(engine, clock, NEHA, "reschedule SL10002")
    assert "is 'delivered' and cannot be rescheduled" in _last_tool_result(provider)
    _call(provider, "logistics_delivery_slots", day="2026-12-07")
    await _say(engine, clock, NEHA, "slot today?")
    assert '"slots": ["14:00-17:00", "17:00-20:00"]' in _last_tool_result(provider)


async def test_reschedule_updates_sheet_and_notifies_owner() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _set(engine, "SL10001", status="delivery_failed")
    _call(
        provider,
        "logistics_reschedule_delivery",
        awb="SL10001",
        day="2026-12-09",
        slot="17:00 - 20:00",
    )
    await _say(engine, clock, NEHA, "reschedule SL10001")
    row = await _shipment(engine, "SL10001")
    assert (row["status"], row["delivery_date"], row["delivery_slot"]) == (
        "rescheduled",
        "2026-12-09",
        "17:00-20:00",
    )
    assert any("Redelivery booked" in t and "SL10001" in t for t in _owner(engine))


# -------------------------------------------------------------------- delivery exception
async def test_failed_delivery_is_idempotent_and_neutral() -> None:
    clock, provider = FakeClock(ist(7, 15, 40)), ScriptedProvider()
    engine = await _engine(clock, provider)
    for _ in range(2):  # the rider app re-sends the same failure
        await _emit(engine, clock, "delivery.failed", awb="SL10001", reason="customer rude")
    messages = _sent(engine, NEHA)
    assert len(messages) == 1 and "customer rude" not in messages[0]
    assert "could not complete delivery of your parcel SL10001" in messages[0]
    assert (await _shipment(engine, "SL10001"))["attempts"] == "1"
    assert sum("customer rude" in t for t in _owner(engine)) == 1
    # a later, new attempt is a new request
    await _set(engine, "SL10001", status="out_for_delivery")
    await _emit(engine, clock, "delivery.failed", awb="SL10001", reason="")
    assert len(_sent(engine, NEHA)) == 2
    assert (await _shipment(engine, "SL10001"))["attempts"] == "2"


async def test_failed_delivery_in_quiet_hours_is_deferred() -> None:
    clock, provider = FakeClock(ist(7, 21, 30)), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _emit(engine, clock, "delivery.failed", awb="SL10001")
    assert _sent(engine, NEHA) == []
    queued = engine.db.outbox.list_all()
    assert len(queued) == 1 and queued[0].reason == "quiet_hours"
    scheduler = Scheduler(engine, clock=clock)
    clock.set(ist(8, 8, 0))
    await scheduler.tick()
    assert len(_sent(engine, NEHA)) == 1


async def test_failed_delivery_to_opted_out_receiver_goes_to_owner() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _say(engine, clock, NEHA, "STOP")
    before = len(_sent(engine, NEHA))
    await _emit(engine, clock, "delivery.failed", awb="SL10001")
    assert len(_sent(engine, NEHA)) == before
    assert any("opted out" in t and "SL10001" in t for t in _owner(engine))


async def test_failed_delivery_follows_receiver_language() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    # Pooja's sheet language is Hindi.
    await _set(engine, "SL10008", status="out_for_delivery")
    await _emit(engine, clock, "delivery.failed", awb="SL10008")
    pooja = Contact(phone="+919000000504")
    assert "डिलीवर नहीं हो पाया" in _sent(engine, pooja)[0]
    # Neha's sheet says English, but she wrote to us in Hinglish: that wins.
    provider.queue({"text": "Ji, aaj aayega."})
    await _say(engine, clock, NEHA, "Mera parcel kab aayega bhaiya?")
    await _emit(engine, clock, "delivery.failed", awb="SL10001")
    assert "deliver nahi ho paya" in _sent(engine, NEHA)[-1]


def test_language_detection() -> None:
    assert detect_language("Mera parcel kab aayega?") == "hinglish"
    assert detect_language("मेरा पार्सल कहाँ है") == "hi"
    assert detect_language("Where is my parcel please") == "en"
    assert detect_language("ok") is None


# ------------------------------------------------------------------------- rider digest
async def test_driver_digest_once_per_rider_without_customer_phones() -> None:
    clock, provider = FakeClock(ist(7, 20, 0)), ScriptedProvider()
    engine = await _engine(clock, provider)
    scheduler = Scheduler(engine, clock=clock)
    clock.set(ist(8, 8, 0))
    await scheduler.tick()
    await engine.run_scheduled("logistics.driver_digest", clock.now())  # manual re-run
    imran, suresh = _sent(engine, IMRAN), _sent(engine, SURESH)
    assert len(imran) == 1 and len(suresh) == 1
    assert "SL10008: Rau, 14:00-17:00" in imran[0] and "Aaj Tue 08 Dec" in imran[0]
    assert "SL10006" in suresh[0] and "Good morning Suresh" in suresh[0]
    assert "+91" not in imran[0] + suresh[0]


async def test_late_digest_run_is_not_sent_to_riders() -> None:
    clock, provider = FakeClock(ist(8, 14, 0)), ScriptedProvider()
    engine = await _engine(clock, provider)
    await engine.run_scheduled("logistics.driver_digest", clock.now())
    assert _sent(engine, IMRAN) == [] and _sent(engine, SURESH) == []
    assert any("was not sent" in t for t in _owner(engine))


# ------------------------------------------------------------------------ proof of delivery
PHOTO = Attachment(kind="image", url="https://media.example/pod-1.jpg", mime_type="image/jpeg")


async def test_pod_request_sent_once_to_assigned_rider() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    for _ in range(2):
        await _emit(engine, clock, "shipment.delivered", awb="SL10001")
    requests = _sent(engine, IMRAN)
    assert len(requests) == 1 and "POD SL10001" in requests[0] and "Imran bhai" in requests[0]
    assert (await _shipment(engine, "SL10001"))["status"] == "delivered"


async def test_rider_photo_is_stored_and_acknowledged() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    result = await _say(engine, clock, IMRAN, "POD SL10001", [PHOTO])
    assert result.workflow == "logistics.pod_upload"
    assert result.reply == "Shukriya Imran bhai, SL10001 ka proof of delivery save ho gaya."
    assert (await _shipment(engine, "SL10001"))["pod_ref"] == PHOTO.url
    rows = await engine.connectors.sheets.find_rows("pod", awb="SL10001")
    assert len(rows) == 1 and rows[0].values["rider_id"] == "R01"
    assert provider.requests == []  # deterministic, no model call


async def test_pod_without_photo_wrong_rider_and_non_rider() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    no_photo = await _say(engine, clock, IMRAN, "POD SL10001")
    assert no_photo.reply is not None and "photo attach" in no_photo.reply
    doc = Attachment(kind="document", filename="invoice.pdf", mime_type="application/pdf")
    not_image = await _say(engine, clock, IMRAN, "POD SL10001", [doc])
    assert not_image.reply == no_photo.reply
    wrong = await _say(engine, clock, SURESH, "POD SL10001", [PHOTO])
    assert wrong.reply is not None and "not assigned to you" in wrong.reply
    stranger = await _say(engine, clock, MALLORY, "proof of delivery for my parcel", [PHOTO])
    assert stranger.reply is not None and "delivery partners" in stranger.reply
    no_awb = await _say(engine, clock, IMRAN, "pod", [PHOTO])
    assert no_awb.reply is not None and "AWB" in no_awb.reply
    assert await engine.connectors.sheets.find_rows("pod", awb="SL10001") == []
    assert (await _shipment(engine, "SL10001"))["pod_ref"] == ""


# --------------------------------------------------------------------------- escalation
async def test_damage_claim_reply_waits_for_owner_and_can_be_rejected() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "complaint",
                        "summary": "SL10002 damaged, wants refund",
                        "draft_reply": "We will refund you in full.",
                    },
                }
            ]
        },
        {"text": "I've passed this to our team."},
    )
    result = await _say(engine, clock, NEHA, "SL10002 arrived damaged, refund please")
    assert result.workflow == "logistics.tracking" and result.approval_ids
    assert _sent(engine, NEHA) == ["I've passed this to our team."]
    await engine.reject(result.approval_ids[0], note="will call")
    assert "We will refund you in full." not in _sent(engine, NEHA)


def test_pre_approved_workflows_are_internal_or_templated() -> None:
    clock = FakeClock(MON_10AM)
    engine = build_engine(
        load_config(PACK.profile_template),
        base_dir=PACK.root,
        provider=ScriptedProvider(),
        clock=clock,
        db=Database(":memory:", clock=clock),
    )
    auto = {n for n, w in engine.workflows.items() if w.approval.auto_approve}
    assert auto == {
        "logistics.delivery_exception",
        "logistics.driver_digest",
        "logistics.proof_of_delivery",
    }
    for name in auto:
        assert engine.workflows[name].handler is not None  # no model-written text
    for name in ("logistics.tracking", "logistics.reschedule"):
        assert "escalate_to_owner" in engine.workflows[name].tools
        assert not engine.workflows[name].approval.auto_approve


# --------------------------------------------------------------------------------- setup
async def test_setup_adds_missing_tabs_to_a_shared_store() -> None:
    clock = FakeClock(MON_10AM)
    registry = default_registry(clock)
    store = InMemorySheetsStore()
    store.create_sheet("appointments", ["appointment_id"])
    registry.register_store("sheets", store)
    await setup(registry, PACK.data_dir)
    assert await store.headers("appointments") == ["appointment_id"]
    assert len(await store.read_rows("shipments")) == 7
    assert len(await store.read_rows("riders")) == 2
    await setup(registry, PACK.data_dir)  # second call does not reload
    assert len(await store.read_rows("shipments")) == 7
