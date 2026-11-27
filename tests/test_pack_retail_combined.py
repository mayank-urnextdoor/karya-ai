"""clinic + real_estate + retail loaded together in one engine (shared stores, no clashes)."""

from __future__ import annotations

from datetime import UTC, datetime

from karya.bootstrap import default_registry
from karya.clock import FakeClock
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import get_pack
from karya.profile import load_config
from karya.storage import Database

MON_10AM = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
NEHA = Contact(phone="+919000000401", name="Neha")
ARJUN = Contact(phone="+919000000301", name="Arjun")


async def _engine(names: list[str]) -> tuple[Engine, FakeClock, ScriptedProvider]:
    clock, provider = FakeClock(MON_10AM), ScriptedProvider()
    packs = [get_pack(n) for n in names]
    engine = Engine(
        profile=load_config(get_pack("retail").profile_template).business,
        packs=packs,
        db=Database(":memory:", clock=clock),
        provider=provider,
        connectors=default_registry(clock),
        clock=clock,
    )
    await engine.setup()
    return engine, clock, provider


async def test_three_packs_share_one_engine_without_tool_clashes() -> None:
    engine, clock, provider = await _engine(["clinic", "real_estate", "retail"])
    names = [t.name for p in engine.packs for t in p.tools]
    assert len(names) == len(set(names))
    sheets = engine.connectors.sheets
    for tab in ("appointments", "listings", "leads", "visits", "stock", "orders", "waitlist"):
        assert await sheets.headers(tab), tab
    assert len(await sheets.read_rows("listings")) == 8
    assert len(await sheets.read_rows("orders")) == 6

    provider.queue(
        {"tool_calls": [{"name": "retail_order_status", "input": {"order_id": "ORD-1042"}}]},
        {"text": "Out for delivery."},
    )
    result = await engine.handle_event(
        Event(
            channel="whatsapp",
            contact=NEHA,
            text="order status for ORD-1042?",
            received_at=clock.now(),
        )
    )
    assert result.workflow == "retail.orders" and result.reply == "Out for delivery."

    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "match_property_listings",
                    "input": {"deal": "sale", "budget_max_inr": 12000000, "bhk": 3},
                }
            ]
        },
        {"text": "One match."},
    )
    result = await engine.handle_event(
        Event(
            channel="whatsapp",
            contact=ARJUN,
            text="3bhk flat to buy, budget 1.2 crore",
            received_at=clock.now(),
        )
    )
    assert result.workflow == "real_estate.enquiry"
    assert "L-102" in provider.requests[-1].messages[-1].content[0].content  # type: ignore[union-attr]


async def test_packs_seed_their_tabs_into_a_store_registered_by_another_pack() -> None:
    engine, _, _ = await _engine(["retail", "real_estate"])
    sheets = engine.connectors.sheets
    assert len(await sheets.read_rows("stock")) == 10
    assert len(await sheets.read_rows("leads")) == 3
    await engine.setup()  # running setup again does not reload or duplicate rows
    assert len(await sheets.read_rows("leads")) == 3
