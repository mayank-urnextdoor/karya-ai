"""Human-in-the-loop: pending -> approve / edit / reject, plus resume and audit."""

from __future__ import annotations

import pytest

from conftest import CUSTOMER, OWNER, EngineFactory, make_pack, message
from karya.clock import FakeClock
from karya.connectors.base import ConnectorRegistry
from karya.engine import ApprovalError, Engine
from karya.llm.scripted import ScriptedProvider
from karya.profile import WorkflowOverride

FRIEND = "+919000000555"


def _to(registry: ConnectorRegistry, phone: str) -> list[str]:
    return [
        s.message.text
        for s in registry.get("whatsapp").sent  # type: ignore[attr-defined]
        if s.contact.phone == phone
    ]


async def _propose_notify(
    engine: Engine, provider: ScriptedProvider, clock: FakeClock, text: str = "Your order shipped"
) -> int:
    provider.queue(
        {"tool_calls": [{"name": "notify", "input": {"phone": FRIEND, "text": text}}]},
        {"text": "I've asked the team to send that."},
    )
    result = await engine.handle_event(message("help notify my friend", clock))
    assert len(result.approval_ids) == 1
    return result.approval_ids[0]


async def test_send_tool_creates_pending_approval_and_sends_nothing(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine()
    approval_id = await _propose_notify(engine, provider, clock)
    assert _to(registry, FRIEND) == []
    tool_result = provider.requests[1].messages[-1].content[0]
    assert "PENDING_OWNER_APPROVAL" in tool_result.content  # type: ignore[union-attr]
    # owner was notified about the pending approval
    assert any(f"Approval #{approval_id}" in t for t in _to(registry, OWNER.phone or ""))
    assert [a.id for a in engine.pending_approvals()] == [approval_id]


async def test_approve_executes_proposed_input(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine()
    approval_id = await _propose_notify(engine, provider, clock)
    decided = await engine.approve(approval_id)
    assert decided.status == "executed" and not decided.edited
    assert _to(registry, FRIEND) == ["Your order shipped"]
    actions = [e.action for e in engine.db.audit.list_all()]
    assert "approval.requested" in actions and "approval.approved" in actions
    steps = engine.db.runs.steps(decided.run_id or 0)
    assert steps[-1].kind == "approval" and steps[-1].payload["status"] == "executed"


async def test_edit_then_approve_uses_edited_input(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine()
    approval_id = await _propose_notify(engine, provider, clock)
    decided = await engine.approve(
        approval_id, edited_input={"phone": FRIEND, "text": "Shipped today!"}
    )
    assert decided.edited
    assert decided.proposed_input["text"] == "Your order shipped"
    assert decided.final_input == {"phone": FRIEND, "text": "Shipped today!"}
    assert _to(registry, FRIEND) == ["Shipped today!"]


async def test_invalid_edit_is_rejected_and_approval_stays_pending(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine()
    approval_id = await _propose_notify(engine, provider, clock)
    with pytest.raises(ApprovalError, match="invalid"):
        await engine.approve(approval_id, edited_input={"phone": FRIEND})
    assert engine.db.approvals.get(approval_id).status == "pending"  # type: ignore[union-attr]
    assert _to(registry, FRIEND) == []


async def test_reject_discards(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine()
    approval_id = await _propose_notify(engine, provider, clock)
    decided = await engine.reject(approval_id, note="not now")
    assert decided.status == "rejected" and decided.note == "not now"
    assert _to(registry, FRIEND) == []
    with pytest.raises(ApprovalError, match="already"):
        await engine.approve(approval_id)
    with pytest.raises(ApprovalError, match="no approval"):
        await engine.reject(9999)


async def test_auto_policy_executes_without_approval(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine(
        workflow_overrides={"testpack.support": WorkflowOverride(auto_approve=["notify"])}
    )
    provider.queue(
        {"tool_calls": [{"name": "notify", "input": {"phone": FRIEND, "text": "hi"}}]},
        {"text": "Sent."},
    )
    result = await engine.handle_event(message("help", clock))
    assert result.approval_ids == []
    assert _to(registry, FRIEND) == ["hi"]


async def test_config_override_cannot_auto_approve_money(
    make_engine: EngineFactory,
) -> None:
    with pytest.raises(ValueError, match="money"):
        make_engine(
            workflow_overrides={"testpack.support": WorkflowOverride(auto_approve=["charge"])}
        )


async def test_unknown_override_is_an_error(make_engine: EngineFactory) -> None:
    with pytest.raises(ValueError, match="unknown workflows"):
        make_engine(workflow_overrides={"testpack.nope": WorkflowOverride()})


async def test_resume_after_approval_lets_agent_tell_customer(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine(make_pack(resume_after_approval=True))
    approval_id = await _propose_notify(engine, provider, clock)
    provider.queue({"text": "Good news: the team has sent the message to your friend."})
    await engine.approve(approval_id)
    resumed = provider.requests[-1]
    assert f"Owner decision on approval #{approval_id}" in resumed.messages[-1].text()
    assert _to(registry, CUSTOMER.phone or "")[-1].startswith("Good news")
    run = engine.db.runs.get(engine.db.approvals.get(approval_id).run_id or 0)  # type: ignore[union-attr]
    assert run is not None and run.status == "completed"


async def test_resume_no_reply_sentinel_sends_nothing(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
    registry: ConnectorRegistry,
) -> None:
    engine = make_engine(make_pack(resume_after_approval=True))
    approval_id = await _propose_notify(engine, provider, clock)
    before = len(_to(registry, CUSTOMER.phone or ""))
    provider.queue({"text": "NO_REPLY"})
    await engine.reject(approval_id)
    assert len(_to(registry, CUSTOMER.phone or "")) == before


async def test_failed_resume_does_not_undo_decision(
    make_engine: EngineFactory,
    provider: ScriptedProvider,
    clock: FakeClock,
) -> None:
    engine = make_engine(make_pack(resume_after_approval=True))
    approval_id = await _propose_notify(engine, provider, clock)
    # no scripted turn queued -> the resume call raises inside the engine
    decided = await engine.approve(approval_id)
    assert decided.status == "executed"
    run = engine.db.runs.get(decided.run_id or 0)
    assert run is not None and run.status == "failed"
