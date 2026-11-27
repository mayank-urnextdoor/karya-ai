"""Opt-out, quiet hours and rate limits, end to end through the engine."""

from __future__ import annotations

from datetime import timedelta

from conftest import CUSTOMER, EngineFactory, message, sent_texts
from karya.clock import FakeClock
from karya.connectors.base import ConnectorRegistry
from karya.engine import OPT_OUT_REPLY
from karya.events import Contact
from karya.llm.scripted import ScriptedProvider
from karya.profile import ComplianceSettings


async def test_stop_opts_out_and_blocks_proactive(
    make_engine: EngineFactory,
    clock: FakeClock,
    registry: ConnectorRegistry,
    provider: ScriptedProvider,
) -> None:
    engine = make_engine()
    result = await engine.handle_event(message("STOP", clock))
    assert result.consent == "opt_out" and result.workflow is None
    assert provider.requests == []  # no LLM call for consent commands
    assert sent_texts(registry) == [OPT_OUT_REPLY]

    outcome = await engine.outbound.send(CUSTOMER, "promo", channel="whatsapp", proactive=True)
    assert (outcome.status, outcome.reason) == ("blocked", "opted_out")
    # nothing but the opt-out confirmation reaches an opted-out contact, not even a reply
    reply = await engine.outbound.send(CUSTOMER, "answer", channel="whatsapp", proactive=False)
    assert (reply.status, reply.reason) == ("blocked", "opted_out")
    assert sent_texts(registry) == [OPT_OUT_REPLY]
    assert "consent.opt_out" in [e.action for e in engine.db.audit.list_all()]


async def test_start_opts_back_in(make_engine: EngineFactory, clock: FakeClock) -> None:
    engine = make_engine()
    await engine.handle_event(message("band karo", clock))
    result = await engine.handle_event(message("START", clock))
    assert result.consent == "opt_in"
    outcome = await engine.outbound.send(CUSTOMER, "hello", channel="whatsapp", proactive=True)
    assert outcome.delivered


async def test_quiet_hours_defer_then_flush(
    make_engine: EngineFactory, clock: FakeClock, registry: ConnectorRegistry
) -> None:
    engine = make_engine()
    clock.set(clock.now().replace(hour=16, minute=0))  # 21:30 IST
    outcome = await engine.outbound.send(CUSTOMER, "reminder", channel="whatsapp", proactive=True)
    assert (outcome.status, outcome.reason) == ("deferred", "quiet_hours")
    assert sent_texts(registry) == []
    assert await engine.outbound.flush_outbox() == []  # still quiet

    clock.advance(timedelta(hours=12))  # 09:30 IST next day
    flushed = await engine.outbound.flush_outbox()
    assert [o.status for o in flushed] == ["sent"]
    assert sent_texts(registry) == ["reminder"]


async def test_reactive_replies_ignore_quiet_hours(
    make_engine: EngineFactory,
    clock: FakeClock,
    registry: ConnectorRegistry,
    provider: ScriptedProvider,
) -> None:
    engine = make_engine()
    clock.set(clock.now().replace(hour=17, minute=0))  # 22:30 IST
    provider.queue({"text": "We open at 10."})
    await engine.handle_event(message("timings?", clock))
    assert sent_texts(registry) == ["We open at 10."]


async def test_opt_out_after_deferral_blocks_delivery(
    make_engine: EngineFactory, clock: FakeClock, registry: ConnectorRegistry
) -> None:
    engine = make_engine()
    clock.set(clock.now().replace(hour=16, minute=0))
    await engine.outbound.send(CUSTOMER, "reminder", channel="whatsapp", proactive=True)
    await engine.handle_event(message("stop", clock))
    clock.advance(timedelta(hours=12))
    flushed = await engine.outbound.flush_outbox()
    assert [(o.status, o.reason) for o in flushed] == [("blocked", "opted_out")]
    assert "reminder" not in sent_texts(registry)


async def test_rate_limit_per_contact(make_engine: EngineFactory, clock: FakeClock) -> None:
    engine = make_engine(compliance=ComplianceSettings(max_outbound_per_contact_per_hour=2))
    other = Contact(phone="+919000000777")
    results = [
        (await engine.outbound.send(CUSTOMER, f"m{i}", channel="whatsapp", proactive=True)).status
        for i in range(3)
    ]
    assert results == ["sent", "sent", "blocked"]
    assert (await engine.outbound.send(other, "x", channel="whatsapp", proactive=True)).delivered
    clock.advance(timedelta(minutes=61))
    assert (
        await engine.outbound.send(CUSTOMER, "later", channel="whatsapp", proactive=True)
    ).delivered
