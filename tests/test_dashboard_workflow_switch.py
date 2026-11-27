"""Runtime workflow on/off switch (used by the dashboard's Workflows page)."""

from __future__ import annotations

import pytest

from conftest import EngineFactory, message
from karya.clock import FakeClock
from karya.events import Event
from karya.llm.scripted import ScriptedProvider
from karya.storage import Database


async def test_disabled_message_workflow_falls_through_to_default(
    make_engine: EngineFactory, provider: ScriptedProvider, clock: FakeClock
) -> None:
    engine = make_engine()
    assert engine.is_workflow_enabled("testpack.support")
    engine.set_workflow_enabled("testpack.support", False, actor="owner:test")
    provider.queue({"text": "default answer"})
    result = await engine.handle_event(message("help", clock))
    assert result.workflow == "testpack.faq"
    # Thread stickiness must not bring a disabled workflow back either.
    engine.set_workflow_enabled("testpack.support", True)
    provider.queue({"text": "support"})
    assert (await engine.handle_event(message("help", clock))).workflow == "testpack.support"
    engine.set_workflow_enabled("testpack.support", False)
    provider.queue({"text": "default again"})
    sticky = await engine.handle_event(message("and another thing", clock))
    assert sticky.workflow == "testpack.faq"
    audit = engine.db.audit.list_all(action_prefix="workflow.")
    assert (audit[0].actor, audit[0].action) == ("owner:test", "workflow.disabled")


async def test_disabled_workflows_skip_events_and_schedules(
    make_engine: EngineFactory, db: Database, clock: FakeClock
) -> None:
    engine = make_engine()
    engine.set_workflow_enabled("testpack.followup", False)
    engine.set_workflow_enabled("testpack.evening", False)
    assert [w.name for w in engine.router.scheduled()] == []
    result = await engine.handle_event(
        Event(type="order.completed", channel="system", received_at=clock.now())
    )
    assert result.run_id is None
    # The switch lives in storage, so a new engine on the same database sees it.
    again = make_engine()
    assert again.disabled_workflows() == {"testpack.followup", "testpack.evening"}
    with pytest.raises(KeyError):
        again.set_workflow_enabled("testpack.unknown", False)
