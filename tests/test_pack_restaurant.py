"""The restaurant pack, end to end through the real engine with scripted model turns."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from karya.clock import FakeClock
from karya.demo import load_demo, run_demo
from karya.engine import Engine
from karya.events import Contact, Event
from karya.language import detect_language
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.packs.restaurant.tools import ORDERS
from karya.profile import WorkflowOverride, load_config
from karya.scheduler import Scheduler
from karya.testing import build_test_engine, tool_results

PACK = get_pack("restaurant")
ARJUN = Contact(phone="+919000000301", name="Arjun")
MALLORY = Contact(phone="+919000000666", name="Mallory")
DEVA = Contact(phone="+919000000303", name="Deva")
FRI_11AM = datetime(2026, 12, 11, 5, 30, tzinfo=UTC)  # Friday 11:00 IST


# ------------------------------------------------------------------------- helpers
async def _engine(
    clock: FakeClock, provider: ScriptedProvider, **overrides: WorkflowOverride
) -> Engine:
    return await build_test_engine(
        [PACK], clock=clock, provider=provider, workflow_overrides=overrides
    )


async def _say(engine: Engine, clock: FakeClock, contact: Contact, text: str) -> Any:
    return await engine.handle_event(
        Event(channel="whatsapp", contact=contact, text=text, received_at=clock.now())
    )


def _call(name: str, **args: Any) -> dict[str, Any]:
    return {"tool_calls": [{"name": name, "input": args}]}


def _to(engine: Engine, contact: Contact) -> list[str]:
    whatsapp = engine.connectors.get("whatsapp")
    return [s.message.text for s in whatsapp.sent if s.contact.phone == contact.phone]  # type: ignore[attr-defined]


async def _reserve(
    engine: Engine,
    clock: FakeClock,
    provider: ScriptedProvider,
    contact: Contact = ARJUN,
    start: str = "2026-12-12T20:00",
    party: int = 4,
) -> None:
    provider.queue(
        _call("reserve_table", start=start, party_size=party, guest_name="Arjun Mehta"),
        {"text": "Booked."},
    )
    await _say(engine, clock, contact, "book a table")


async def _order(
    engine: Engine, clock: FakeClock, provider: ScriptedProvider, contact: Contact = ARJUN
) -> Any:
    provider.queue(
        _call(
            "place_takeaway_order",
            lines=[{"item": "Dal Makhani", "qty": 2}, {"item": "butter naan", "qty": 4}],
            pickup_time="2026-12-11T13:30",
            customer_name="Arjun Mehta",
        ),
        _call("confirm_takeaway_order", order_id="ord_0003"),
        {"text": "The restaurant will confirm shortly."},
    )
    return await _say(engine, clock, contact, "takeaway order please")


# --------------------------------------------------------------------------- shape
def test_pack_is_discoverable() -> None:
    assert "restaurant" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "restaurant.reservations",
        "restaurant.orders",
        "restaurant.review_replies",
        "restaurant.low_stock",
    ]
    defaults = [w for w in PACK.workflows if getattr(w.trigger, "default", False)]
    assert [w.name for w in defaults] == ["orders"]
    tools = {t.name: t.risk for t in PACK.tools}
    assert tools["apply_takeaway_discount"] == "money"
    assert tools["confirm_takeaway_order"] == "send"
    assert tools["post_guest_review_reply"] == "send"
    for wf in PACK.workflows:
        if wf.handler is None and wf.trigger.__class__.__name__ == "OnMessage":
            assert "escalate_to_owner" in wf.tools


def test_sample_profile_is_fictional() -> None:
    config = load_config(PACK.profile_template)
    assert "(Sample data.)" in config.business.description
    assert config.business.owner.phone is not None
    assert config.business.owner.phone.startswith("+91900000")


# ---------------------------------------------------------------------------- demos
async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "route -> restaurant.reservations (keyword)" in text
    assert "tool reserve_table" in text and "-> ok" in text
    # allergy: escalated, never promised; the manager's edited reply is what went out
    assert "tool escalate_to_owner" in text and "approval #1 pending" in text
    assert "can't promise any dish is free from traces" in text
    assert "Hi Arjun, manager here." in text
    # order confirmation only after the owner approved, in English
    assert "confirm_takeaway_order" in text and "approval #2 pending" in text
    assert "your takeaway order ord_0003 at Rasoi Junction is confirmed" in text
    assert "Total Rs 740" in text
    assert "scheduler fired restaurant.low_stock -> completed" in text
    assert "- Paneer: 3 kg left" in text
    # review reply approved during quiet hours: queued, delivered next morning
    assert '"reply_status": "queued"' in text
    assert text.rstrip().endswith("Hope to see you again soon.")
    engine = result.engine
    order = (await engine.connectors.sheets.find_rows("orders", order_id="ord_0003"))[0]
    assert order.values["status"] == "confirmed" and order.values["total_inr"] == "740"
    review = (await engine.connectors.sheets.find_rows("reviews", review_id="rev_0004"))[0]
    assert review.values["reply_status"] == "queued"
    escalation = engine.db.approvals.get(1)
    assert escalation is not None and escalation.edited


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    assert "LARGE PARTY: 12 guests for Simran Kaur" in text
    assert "request_large_party_booking" in text and "approval #1 pending" in text
    assert '"party_size": 12' in text and "approval #1 -> executed" in text
    # templated confirmation follows the guest's language
    assert '"language": "hinglish"' in text
    assert "aapka takeaway order ord_0003 confirm ho gaya hai" in text
    assert "consent: opt_out" in text
    assert "approval #3 -> failed" in text and "opted_out" in text
    simran = [s.message.text for s in result.sent if s.contact.phone == "+919000000302"]
    assert not any("shukriya" in t for t in simran)


# ------------------------------------------------------------------- reservations
async def test_cannot_cancel_someone_elses_reservation() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _reserve(engine, clock, provider)
    for rid in ("apt_0001", "apt_0999"):
        provider.queue(_call("cancel_reservation", reservation_id=rid), {"text": "Not found."})
        await _say(engine, clock, MALLORY, f"cancel reservation {rid}")
    errors = [r for r in tool_results(provider) if "no active reservation" in r]
    # "not yours" and "missing" look exactly the same
    assert errors == [
        "ERROR: no active reservation apt_0001 for this customer",
        "ERROR: no active reservation apt_0999 for this customer",
    ]
    event = await engine.connectors.calendar.get_event("apt_0001")
    assert event is not None and event.status == "confirmed"
    provider.queue(_call("list_my_reservations"), {"text": "None."})
    await _say(engine, clock, MALLORY, "my reservations?")
    assert tool_results(provider)[-1] == "[]"


async def test_large_party_needs_the_owner() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        _call("reserve_table", start="2026-12-12T20:00", party_size=12, guest_name="Big Group"),
        _call(
            "request_large_party_booking",
            start="2026-12-12T20:00",
            party_size=12,
            guest_name="Big Group",
        ),
        {"text": "The manager will confirm."},
    )
    result = await _say(engine, clock, ARJUN, "table for 12 people")
    assert "call request_large_party_booking" in tool_results(provider)[0]
    assert len(result.approval_ids) == 1
    assert (
        await engine.connectors.calendar.list_events(clock.now(), clock.now() + timedelta(9)) == []
    )
    provider.queue({"text": "Sorry, we cannot host 12 tomorrow."})
    await engine.reject(result.approval_ids[0], note="private event that night")
    assert (
        await engine.connectors.calendar.list_events(clock.now(), clock.now() + timedelta(9)) == []
    )
    assert _to(engine, ARJUN)[-1] == "Sorry, we cannot host 12 tomorrow."


async def test_capacity_and_hours_are_enforced() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    # 5 parties of 8 fill the 40 covers at 20:00
    for i in range(5):
        guest = Contact(phone=f"+91900000041{i}", name=f"G{i}")
        await _reserve(engine, clock, provider, contact=guest, party=8)
    provider.queue(
        _call("find_tables", day="2026-12-12", party_size=2, part_of_day="dinner"),
        {"text": "options"},
    )
    await _say(engine, clock, ARJUN, "table for 2 tomorrow?")
    found = tool_results(provider)[-1]
    assert '"20:00"' not in found and '"19:00"' not in found and '"22:00"' in found
    for start, error in [
        ("2026-12-12T20:00", "not enough seats"),
        ("2026-12-12T23:00", "outside service"),  # would end after closing
        ("2026-12-11T11:30", "too soon"),
        ("2026-12-14T13:00", "outside service"),  # Monday lunch: closed
    ]:
        provider.queue(
            _call("reserve_table", start=start, party_size=2, guest_name="Arjun M"),
            {"text": "sorry"},
        )
        await _say(engine, clock, ARJUN, "book a table")
        assert error in tool_results(provider)[-1], start


# --------------------------------------------------------------------------- orders
async def test_order_prices_come_from_the_menu_and_need_owner_confirmation() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    result = await _order(engine, clock, provider)
    placed = tool_results(provider)[0]
    assert '"total_inr": 740' in placed and '"packing_inr": 20' in placed
    assert len(result.approval_ids) == 1
    # nothing but the agent's own reply reached the guest before approval
    assert _to(engine, ARJUN) == ["The restaurant will confirm shortly."]
    provider.queue({"text": "NO_REPLY"})
    approval = await engine.approve(result.approval_ids[0])
    assert approval.status == "executed"
    assert (
        "is confirmed: 2 x Dal Makhani (Rs 240); 4 x Butter Naan (Rs 60)" in _to(engine, ARJUN)[-1]
    )
    assert len(_to(engine, ARJUN)) == 2  # NO_REPLY was not sent


async def test_order_validation() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    cases = [
        ([{"item": "Pizza", "qty": 1}], "2026-12-11T13:30", "not on the menu"),
        ([{"item": "Kulfi", "qty": 1}], "2026-12-11T13:30", "not available today"),
        ([{"item": "Chole", "qty": 1}], "2026-12-11T11:10", "at least 30 minutes"),
        ([{"item": "Chole", "qty": 1}], "2026-12-11T17:00", "kitchen is closed"),
    ]
    for lines, pickup, error in cases:
        provider.queue(
            _call("place_takeaway_order", lines=lines, pickup_time=pickup, customer_name="A M"),
            {"text": "sorry"},
        )
        await _say(engine, clock, ARJUN, "order takeaway")
        assert error in tool_results(provider)[-1], error
    assert len(await engine.connectors.sheets.read_rows("orders")) == 2  # samples only


async def test_cannot_confirm_or_see_someone_elses_order() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _order(engine, clock, provider)
    provider.queue(_call("confirm_takeaway_order", order_id="ord_0003"), {"text": "ok"})
    result = await _say(engine, clock, MALLORY, "confirm my order ord_0003")
    provider.queue({"text": "NO_REPLY"})
    approved = await engine.approve(result.approval_ids[0])
    assert approved.status == "failed" and "no order ord_0003 for this customer" in str(
        approved.result
    )
    provider.queue(_call("my_takeaway_orders"), {"text": "none"})
    await _say(engine, clock, MALLORY, "my order status")
    assert tool_results(provider)[-1] == "[]"
    row = (await engine.connectors.sheets.find_rows("orders", order_id="ord_0003"))[0]
    assert row.values["status"] == "awaiting_confirmation"


async def _manual_order(engine: Engine, order_id: str, contact: Contact) -> None:
    """A row the owner typed into the sheet by hand."""
    await engine.connectors.sheets.append_row(
        ORDERS,
        {
            "order_id": order_id,
            "phone": contact.phone or "",
            "customer_name": contact.name or "",
            "items": "1 x Chole (Rs 200)",
            "subtotal_inr": "200",
            "packing_inr": "0",
            "discount_inr": "0",
            "total_inr": "200",
            "created_at": "2026-12-11T10:30+05:30",
            "pickup_time": "2026-12-11T13:30+05:30",
            "status": "awaiting_confirmation",
        },
    )


async def test_new_order_ids_never_reuse_an_existing_id() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _manual_order(engine, "ord_0004", DEVA)  # rows: 0001, 0002, 0004
    provider.queue(
        _call(
            "place_takeaway_order",
            lines=[{"item": "Chole", "qty": 1}],
            pickup_time="2026-12-11T13:30",
            customer_name="Arjun Mehta",
        ),
        {"text": "ok"},
    )
    await _say(engine, clock, ARJUN, "takeaway order please")
    ids = [r.values["order_id"] for r in await engine.connectors.sheets.read_rows(ORDERS)]
    assert len(ids) == len(set(ids)) == 4
    assert ids[-1] == "ord_0005"


async def test_next_sequential_id_is_unique_for_concurrent_runs() -> None:
    from karya.tools import next_sequential_id

    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    workflow = engine.workflows["restaurant.orders"]
    ctx = engine.tool_context(
        workflow, contact=ARJUN, thread_id=None, channel="whatsapp", event=None, run_id=None
    )
    stale = await engine.connectors.sheets.read_rows(ORDERS)  # both runs read this snapshot
    first = next_sequential_id(ctx, stale, column="order_id", prefix="ord_")
    second = next_sequential_id(ctx, stale, column="order_id", prefix="ord_")
    assert (first, second) == ("ord_0003", "ord_0004")


async def test_duplicate_order_id_resolves_to_the_customers_own_row() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _manual_order(engine, "ord_0009", MALLORY)
    await _manual_order(engine, "ord_0009", ARJUN)
    provider.queue(_call("confirm_takeaway_order", order_id="ord_0009"), {"text": "ok"})
    result = await _say(engine, clock, ARJUN, "confirm my order ord_0009")
    provider.queue({"text": "NO_REPLY"})
    approved = await engine.approve(result.approval_ids[0])
    assert approved.status == "executed"
    rows = await engine.connectors.sheets.find_rows(ORDERS, order_id="ord_0009")
    assert [r.values["status"] for r in rows] == ["awaiting_confirmation", "confirmed"]

    # two rows with the same id for the same customer: refused, not guessed
    await _manual_order(engine, "ord_0010", ARJUN)
    await _manual_order(engine, "ord_0010", ARJUN)
    provider.queue(_call("confirm_takeaway_order", order_id="ord_0010"), {"text": "ok"})
    result = await _say(engine, clock, ARJUN, "confirm my order ord_0010")
    provider.queue({"text": "NO_REPLY"})
    assert (await engine.approve(result.approval_ids[0])).status == "failed"


async def test_discount_is_money_and_always_needs_the_owner() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    await _order(engine, clock, provider)
    provider.queue(
        _call("apply_takeaway_discount", order_id="ord_0003", discount_inr=72, reason="WEEKDAY10"),
        _call("apply_takeaway_discount", order_id="ord_0003", discount_inr=500, reason="WEEKDAY10"),
        {"text": "The owner will confirm the offer."},
    )
    result = await _say(engine, clock, ARJUN, "can I use offer WEEKDAY10 on my order")
    first, second = result.approval_ids[-2:]
    assert (await engine.approve(first)).status == "executed"
    too_much = await engine.approve(second)
    assert too_much.status == "failed" and "above the allowed maximum" in str(too_much.result)
    row = (await engine.connectors.sheets.find_rows("orders", order_id="ord_0003"))[0]
    assert row.values["total_inr"] == str(740 - 72)
    with pytest.raises(ValueError, match="cannot be auto-approved"):
        await _engine(
            clock,
            provider,
            **{"restaurant.orders": WorkflowOverride(auto_approve=["apply_takeaway_discount"])},
        )


async def test_allergy_escalation_never_reaches_guest_without_owner() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        _call("menu_lookup", query="chole"),
        _call(
            "escalate_to_owner",
            category="other",
            summary="peanut allergy, asks if chole is safe",
            draft_reply="Yes, chole is 100% safe for you",
        ),
        {"text": "I can't promise that; the manager will reply here."},
    )
    result = await _say(engine, clock, ARJUN, "I have a peanut allergy, is chole safe?")
    assert result.workflow == "restaurant.orders"
    lookup = tool_results(provider)[0]
    assert '"guarantee": "none' in lookup and "cannot guarantee" in lookup
    provider.queue({"text": "NO_REPLY"})
    await engine.reject(result.approval_ids[0], note="will call")
    assert "Yes, chole is 100% safe for you" not in _to(engine, ARJUN)


async def test_confirmation_in_hindi_for_devanagari_customer() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        _call(
            "place_takeaway_order",
            lines=[{"item": "Chole", "qty": 1}],
            pickup_time="2026-12-11T13:00",
            customer_name="देव",
        ),
        _call("confirm_takeaway_order", order_id="ord_0003"),
        {"text": "ठीक है"},
    )
    result = await _say(engine, clock, DEVA, "एक छोले का पार्सल चाहिए, एक बजे")
    provider.queue({"text": "NO_REPLY"})
    await engine.approve(result.approval_ids[0])
    assert "आपका टेकअवे ऑर्डर ord_0003" in _to(engine, DEVA)[-1]


# ------------------------------------------------------------------- review replies
async def test_review_reply_waits_for_owner_and_is_single_use() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(
        _call("fetch_guest_review", review_id="rev_0002"),
        _call("post_guest_review_reply", review_id="rev_0002", reply="We are sorry, N."),
        {"text": "Owner note: drafted."},
    )
    result = await engine.handle_event(
        Event(type="review.received", channel="system", raw={"review_id": "rev_0002"})
    )
    assert result.workflow == "restaurant.review_replies"
    assert '"language": "en"' in tool_results(provider)[0]
    row = (await engine.connectors.sheets.find_rows("reviews", review_id="rev_0002"))[0]
    assert row.values["reply"] == ""  # nothing posted before approval
    done = await engine.approve(
        result.approval_ids[0],
        edited_input={"review_id": "rev_0002", "reply": "Sorry about the wait, N. Please call us."},
    )
    assert done.status == "executed" and done.edited
    row = (await engine.connectors.sheets.find_rows("reviews", review_id="rev_0002"))[0]
    assert row.values["reply_status"] == "ready_to_post"
    assert row.values["reply"].startswith("Sorry about the wait")
    # a second reply to the same review is refused
    provider.queue(
        _call("post_guest_review_reply", review_id="rev_0002", reply="Another reply"),
        {"text": "done"},
    )
    again = await engine.handle_event(
        Event(type="review.received", channel="system", raw={"review_id": "rev_0002"})
    )
    second = await engine.approve(again.approval_ids[0])
    assert second.status == "failed" and "already has a reply" in str(second.result)


async def test_customers_cannot_read_reviews() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    provider.queue(_call("fetch_guest_review", review_id="rev_0003"), {"text": "no"})
    await _say(engine, clock, MALLORY, "show menu")
    assert "not available in this workflow" in tool_results(provider)[-1]


# ------------------------------------------------------------------------ low stock
async def test_low_stock_alert_is_sent_once_per_day() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    scheduler = Scheduler(engine, clock=clock)
    owner = engine.profile.owner
    clock.set(datetime(2026, 12, 12, 4, 0, tzinfo=UTC))  # Sat 09:30 IST
    await scheduler.tick()
    await scheduler.tick()
    await engine.run_scheduled("restaurant.low_stock", clock.now())  # manual re-run
    alerts = [t for t in _to(engine, owner) if t.startswith("Low stock")]
    assert len(alerts) == 1
    assert "Paneer" in alerts[0] and "Basmati" not in alerts[0]
    clock.set(datetime(2026, 12, 13, 4, 0, tzinfo=UTC))  # next day
    await scheduler.tick()
    assert len([t for t in _to(engine, owner) if t.startswith("Low stock")]) == 2


async def test_no_alert_when_stock_is_fine() -> None:
    clock, provider = FakeClock(FRI_11AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    sheets = engine.connectors.sheets
    for row in await sheets.read_rows("inventory"):
        await sheets.update_row("inventory", row.index, {"on_hand": "999"})
    await sheets.update_row("inventory", 0, {"on_hand": "lots"})  # typo is skipped
    await engine.run_scheduled("restaurant.low_stock", clock.now())
    assert not [t for t in _to(engine, engine.profile.owner) if t.startswith("Low stock")]


# ------------------------------------------------------------------------- language
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hi! Do you have a table for 4 tomorrow at 8 pm?", "en"),
        ("kal raat 8 baje table mil jayega?", "hinglish"),
        ("2 Paneer Tikka aur 1 Veg Manchurian parcel kar do", "hinglish"),
        ("कल रात के लिए टेबल चाहिए", "hi"),
        ("ok", None),
        ("haan ji", "hinglish"),
    ],
)
def test_detect_language(text: str, expected: str | None) -> None:
    assert detect_language(text) == expected
