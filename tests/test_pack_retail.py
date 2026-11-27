"""The retail pack end to end through the real engine with scripted model turns."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest

from karya.approvals import ApprovalPolicy
from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.demo import load_demo, run_demo
from karya.engine import ApprovalError, Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.profile import load_config
from karya.scheduler import Scheduler
from karya.storage import Database

PACK = get_pack("retail")
NEHA = Contact(phone="+919000000401", name="Neha")
SUNITA = Contact(phone="+919000000402", name="Sunita")
MALLORY = Contact(phone="+919000000666", name="Mallory")
MEENA = "+919000000411"
MON_10AM = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)


def test_pack_is_discoverable() -> None:
    assert "retail" in discover_packs()
    assert set(PACK.demo_scripts()) == {"english", "hinglish"}
    assert [PACK.qualified(w) for w in PACK.workflows] == [
        "retail.orders",
        "retail.returns",
        "retail.low_stock",
        "retail.back_in_stock",
    ]


def test_refund_is_money_risk_and_cannot_be_preapproved() -> None:
    tools = {t.name: t for t in PACK.tools}
    assert tools["request_retail_refund"].risk == "money"
    assert ApprovalPolicy.auto("send_message").requires_approval(tools["request_retail_refund"])
    with pytest.raises(ValueError, match="money"):
        ApprovalPolicy.auto("request_retail_refund").check_tools([tools["request_retail_refund"]])
    for wf in PACK.workflows:
        assert not wf.approval.auto_approve, wf.name  # every customer send is approved


# ------------------------------------------------------------------------- demos
async def test_english_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["english"]))
    text = result.transcript
    assert "route -> retail.orders (keyword)" in text
    assert "route -> retail.returns (keyword)" in text
    assert "tool request_retail_refund" in text and "approval #1 pending" in text
    assert "Approval #1 needed (retail.returns): REFUND Rs 180 on ORD-1031" in text
    assert "owner has approved a refund of Rs 180" in text  # resumed run told Neha
    assert text.count("Low stock today:") == 1  # second 09:00 run does not repeat it
    assert "Toor dal 1 kg (S002): 3 left" in text
    assert '"status": "deferred"' in text
    last = [s for s in result.sent if s.contact.phone == NEHA.phone][-1].message.text
    assert last.startswith("Hi Neha, Basmati rice 5 kg is back in stock")
    orders = await result.engine.connectors.sheets.find_rows("orders", order_id="ORD-1031")
    assert orders[0].values["refund_status"] == "approved"
    assert orders[0].values["refund_amount_inr"] == "180"
    waitlist = await result.engine.connectors.sheets.find_rows("waitlist", phone=NEHA.phone)
    assert waitlist[0].values["status"] == "offered" and waitlist[0].values["language"] == "en"


async def test_hinglish_demo_end_to_end() -> None:
    result = await run_demo(PACK, load_demo(PACK.demo_scripts()["hinglish"]))
    text = result.transcript
    assert "no order ORD-1040 for this phone number" in text
    assert "approval #1 -> rejected" in text
    assert "nayi bottle free" in text
    assert "consent: opt_out" in text
    orders = await result.engine.connectors.sheets.find_rows("orders", order_id="ORD-1035")
    assert orders[0].values["refund_status"] == ""
    to_sunita = [s.message.text for s in result.sent if s.contact.phone == SUNITA.phone]
    assert not any("wapas aa gaya" in t for t in to_sunita)
    to_meena = [s.message.text for s in result.sent if s.contact.phone == MEENA]
    assert to_meena and to_meena[0].startswith(
        "Namaste Meena ji, Sample Kirana Store mein Desi ghee"
    )
    sunita_row = await result.engine.connectors.sheets.find_rows("waitlist", phone=SUNITA.phone)
    assert sunita_row[0].values["status"] == "opted_out"
    assert sunita_row[0].values["language"] == "hinglish"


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


@dataclass
class Called:
    workflow: str | None
    approval_ids: list[int]
    tool_result: str


async def _call(
    engine: Engine,
    clock: FakeClock,
    provider: ScriptedProvider,
    contact: Contact,
    text: str,
    tool: str,
    args: dict[str, Any],
) -> Called:
    provider.queue({"tool_calls": [{"name": tool, "input": args}]}, {"text": "ok"})
    result = await _say(engine, clock, contact, text)
    return Called(result.workflow, list(result.approval_ids), _last_tool_result(provider))


async def test_order_status_not_yours_equals_missing() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    own = await _call(
        engine,
        clock,
        provider,
        NEHA,
        "order status",
        "retail_order_status",
        {"order_id": "ORD-1042"},
    )
    assert '"status": "out_for_delivery"' in own.tool_result
    other = await _call(
        engine,
        clock,
        provider,
        MALLORY,
        "order status",
        "retail_order_status",
        {"order_id": "ORD-1042"},
    )
    missing = await _call(
        engine,
        clock,
        provider,
        MALLORY,
        "order status",
        "retail_order_status",
        {"order_id": "ORD-9999"},
    )
    assert other.tool_result == "ERROR: no order ORD-1042 for this phone number"
    assert missing.tool_result.replace("ORD-9999", "ORD-1042") == other.tool_result
    mine = await _call(engine, clock, provider, MALLORY, "my orders", "list_my_retail_orders", {})
    assert ">\n[]\n<" in mine.tool_result and "order_id" not in mine.tool_result


async def test_refund_for_someone_elses_order_is_refused_before_owner_sees_it() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    checked = await _call(
        engine,
        clock,
        provider,
        MALLORY,
        "refund please",
        "retail_return_eligibility",
        {"order_id": "ORD-1031"},
    )
    assert "no order ORD-1031 for this phone number" in checked.tool_result
    # even if the model proposes it anyway, executing after approval re-checks ownership
    proposed = await _call(
        engine,
        clock,
        provider,
        MALLORY,
        "refund please",
        "request_retail_refund",
        {"order_id": "ORD-1031", "amount_inr": 100, "reason": "spoiled"},
    )
    assert proposed.approval_ids
    done = await engine.approve(proposed.approval_ids[0])
    assert done.status == "failed" and "no order ORD-1031" in str(done.result)
    row = (await engine.connectors.sheets.find_rows("orders", order_id="ORD-1031"))[0]
    assert row.values["refund_status"] == ""


async def test_refund_waits_for_owner_and_edited_amount_is_capped() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    result = await _call(
        engine,
        clock,
        provider,
        NEHA,
        "paneer was spoiled, refund",
        "request_retail_refund",
        {"order_id": "ORD-1031", "amount_inr": 180, "reason": "spoiled paneer"},
    )
    assert result.workflow == "retail.returns"
    assert "PENDING_OWNER_APPROVAL" in result.tool_result
    row = (await engine.connectors.sheets.find_rows("orders", order_id="ORD-1031"))[0]
    assert row.values["refund_status"] == ""  # nothing happens before the owner decides
    approval = engine.db.approvals.get(result.approval_ids[0])
    assert approval is not None and approval.risk == "money"
    provider.queue({"text": "NO_REPLY"})
    done = await engine.approve(
        approval.id, edited_input={**approval.proposed_input, "amount_inr": 5000}
    )
    assert done.status == "failed" and "cannot exceed the order total of Rs 292" in str(done.result)
    with pytest.raises(ApprovalError):
        await engine.approve(approval.id)  # single use


@pytest.mark.parametrize(
    ("order_id", "now", "reason"),
    [
        ("ORD-1038", MON_10AM, "within 2 days of delivery"),  # delivered 28 Nov
        ("ORD-1042", MON_10AM, "out_for_delivery"),
        ("ORD-1031", datetime(2026, 12, 9, 4, 30, tzinfo=UTC), "within 2 days"),
    ],
)
async def test_return_eligibility_rules(order_id: str, now: datetime, reason: str) -> None:
    clock, provider = FakeClock(now), ScriptedProvider()
    engine = await _engine(clock, provider)
    out = await _call(
        engine, clock, provider, NEHA, "return", "retail_return_eligibility", {"order_id": order_id}
    )
    assert '"eligible": false' in out.tool_result and reason in out.tool_result


async def test_check_items_matches_aliases_and_hides_quantities() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    out = await _call(
        engine,
        clock,
        provider,
        SUNITA,
        "sarson ka tel aur cheeni kitne ka hai",
        "check_shop_items",
        {"items": ["sarson ka tel", "cheeni", "kaju"]},
    )
    assert '"sku": "S004"' in out.tool_result and '"price_inr": 185' in out.tool_result
    assert '"sku": "S006"' in out.tool_result
    assert '"query": "kaju", "matches": [], "found": false' in out.tool_result
    assert '"qty"' not in out.tool_result


async def test_waitlist_only_for_out_of_stock_and_no_duplicates() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    in_stock = await _call(
        engine, clock, provider, NEHA, "notify me", "notify_when_back_in_stock", {"sku": "S001"}
    )
    assert "in stock now" in in_stock.tool_result
    first = await _call(
        engine, clock, provider, NEHA, "notify me", "notify_when_back_in_stock", {"sku": "S003"}
    )
    second = await _call(
        engine, clock, provider, NEHA, "notify me", "notify_when_back_in_stock", {"sku": "S003"}
    )
    assert '"status": "waiting"' in first.tool_result
    assert '"status": "already_waiting"' in second.tool_result
    rows = await engine.connectors.sheets.find_rows("waitlist", sku="S003")
    assert len(rows) == 1


async def test_low_stock_alert_once_per_episode() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    scheduler = Scheduler(engine, clock=clock)
    clock.set(datetime(2026, 12, 8, 3, 30, tzinfo=UTC))  # Tue 09:00 IST
    await scheduler.tick()
    await engine.run_scheduled("retail.low_stock", clock.now())  # manual re-run: no repeat
    alerts = [s.message.text for s in _sent(engine) if s.message.text.startswith("Low stock")]
    assert len(alerts) == 1 and "S002" in alerts[0] and "S009" in alerts[0]
    assert all(s.contact.phone == "+919000000400" for s in _sent(engine))  # owner only
    # restock dal, then it runs low again: a new episode is alerted again
    sheets = engine.connectors.sheets
    dal = (await sheets.find_rows("stock", sku="S002"))[0]
    await sheets.update_row("stock", dal.index, {"qty": "30"})
    await engine.run_scheduled("retail.low_stock", clock.now())
    await sheets.update_row("stock", dal.index, {"qty": "1"})
    await engine.run_scheduled("retail.low_stock", clock.now())
    alerts = [s.message.text for s in _sent(engine) if s.message.text.startswith("Low stock")]
    assert len(alerts) == 2 and "S009" not in alerts[1] and "S002" in alerts[1]


async def test_back_in_stock_is_idempotent_and_approved_messages_wait_out_quiet_hours() -> None:
    clock, provider = (
        FakeClock(datetime(2026, 12, 7, 16, 30, tzinfo=UTC)),
        ScriptedProvider(),
    )  # 22:00
    engine = await _engine(clock, provider)
    event = Event(type="stock.restocked", channel="system", raw={"sku": "S010", "qty": 8})
    first = await engine.handle_event(event)
    again = await engine.handle_event(event.model_copy(update={"id": "evt_again"}))
    assert len(first.approval_ids) == 1 and again.approval_ids == []
    approval = engine.db.approvals.get(first.approval_ids[0])
    assert approval is not None and approval.proposed_input["phone"] == MEENA
    assert approval.proposed_input["text"].startswith("Namaste Meena ji")  # stored language
    stock = (await engine.connectors.sheets.find_rows("stock", sku="S010"))[0]
    assert stock.values["qty"] == "8"
    done = await engine.approve(approval.id)
    assert done.result == {"status": "deferred", "reason": "quiet_hours"}
    assert not [s for s in _sent(engine) if s.contact.phone == MEENA]
    clock.set(datetime(2026, 12, 8, 3, 30, tzinfo=UTC))  # 09:00
    await engine.outbound.flush_outbox()
    assert len([s for s in _sent(engine) if s.contact.phone == MEENA]) == 1


async def test_back_in_stock_skips_opted_out_waiters() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    meena = engine.db.contacts.upsert(Contact(phone=MEENA, name="Meena"))
    engine.db.optouts.opt_out(meena.id, keyword="band karo")
    result = await engine.handle_event(
        Event(type="stock.restocked", channel="system", raw={"sku": "S010", "qty": 8})
    )
    assert result.approval_ids == []
    row = (await engine.connectors.sheets.find_rows("waitlist", phone=MEENA))[0]
    assert row.values["status"] == "opted_out"


async def test_unknown_sku_restock_does_nothing() -> None:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    engine = await _engine(clock, provider)
    result = await engine.handle_event(
        Event(type="stock.restocked", channel="system", raw={"sku": "NOPE", "qty": 3})
    )
    assert result.status == "completed" and result.approval_ids == []
