"""The engine: receives events, routes them, runs workflows and applies approvals.

Typical wiring (``karya run`` and ``karya simulate`` do this for you)::

    engine = Engine(profile=profile, packs=[get_pack("clinic")], db=Database("karya.db"),
                    provider=AnthropicProvider(), connectors=registry)
    await engine.setup()                 # seeds pack stores
    await engine.start()                 # starts connectors; they call engine.handle_event
    result = await engine.handle_event(event)
    await engine.approve(approval_id, edited_input={...})
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from karya.agent import AgentRuntime
from karya.approvals import ToolGate, ToolOutcome
from karya.builtin_tools import BUILTIN_TOOLS
from karya.clock import Clock, SystemClock
from karya.compliance import classify_consent, redact
from karya.connectors.base import ConnectorRegistry
from karya.events import Contact, Event
from karya.language import record_inbound_language
from karya.llm.base import ChatMessage, LLMProvider, TextBlock
from karya.models import Approval, ApprovalStatus, RunStatus
from karya.outbound import OutboundGateway, SendOutcome
from karya.pack import Pack
from karya.profile import (
    BusinessProfile,
    ComplianceSettings,
    LLMSettings,
    WorkflowOverride,
)
from karya.prompts import build_system_prompt, turn_header, wrap_untrusted
from karya.storage import Database
from karya.tools import AnyTool, ToolContext
from karya.workflows import IntentClassifier, Router, Workflow, WorkflowContext

__all__ = ["ApprovalError", "Engine", "EngineResult"]

log = logging.getLogger("karya.engine")

OPT_OUT_REPLY = (
    "You have been unsubscribed and will not receive further messages from us. "
    "Reply START to subscribe again. / Aapko ab humse aur messages nahi aayenge. "
    "Dobara shuru karne ke liye START bhejein."
)
HOLDING_REPLY = (
    "Thanks for your messages. Our team will get back to you shortly. / Aapke messages "
    "mil gaye hain, hamari team jaldi aapse sampark karegi."
)
OPT_IN_REPLY = (
    "You are subscribed again. Reply STOP at any time to unsubscribe. / Aap dobara "
    "subscribe ho gaye hain. Band karne ke liye STOP bhejein."
)

_STATE_NAMESPACE = "core"
_DISABLED_KEY = "workflows.disabled"
_UNVERIFIED_RUN = "run.unverified_sender:"
_BUDGET_NOTICE = "budget.notice:"
TRUNCATION_MARK = " [message truncated]"


class ApprovalError(RuntimeError):
    """Raised for invalid approval decisions (unknown id, already decided, bad input)."""


@dataclass
class EngineResult:
    event_id: str
    workflow: str | None = None
    route_reason: str | None = None
    run_id: int | None = None
    status: RunStatus | None = None
    reply: str | None = None
    sends: list[SendOutcome] = field(default_factory=list)
    approval_ids: list[int] = field(default_factory=list)
    consent: str | None = None


class Engine:
    def __init__(
        self,
        *,
        profile: BusinessProfile,
        packs: Sequence[Pack],
        db: Database,
        provider: LLMProvider,
        connectors: ConnectorRegistry,
        clock: Clock | None = None,
        compliance: ComplianceSettings | None = None,
        llm: LLMSettings | None = None,
        workflow_overrides: Mapping[str, WorkflowOverride] | None = None,
        classifier: IntentClassifier | None = None,
        tie_breaker: IntentClassifier | None = None,
        data_dir: Path | None = None,
        history_limit: int = 20,
    ) -> None:
        self.profile = profile
        # Sorted so nothing (routing, seeding, event fan-out) depends on the order packs
        # are listed in karya.yaml.
        self.packs = sorted(packs, key=lambda p: p.name)
        self.primary_pack = _primary_pack(profile, self.packs)
        self.db = db
        self.provider = provider
        self.connectors = connectors
        self.clock = clock or db.clock or SystemClock()
        self.compliance = compliance or ComplianceSettings()
        self.llm = llm or LLMSettings()
        self.data_dir = data_dir
        self.history_limit = history_limit
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._thread_waiters: dict[str, int] = {}

        self.tools: dict[str, AnyTool] = {t.name: t for t in BUILTIN_TOOLS}
        self.workflows: dict[str, Workflow] = {}
        self._pack_of: dict[str, Pack] = {}
        overrides = dict(workflow_overrides or {})
        for pack in self.packs:
            for pack_tool in pack.tools:
                if pack_tool.name in self.tools:
                    raise ValueError(f"tool name clash: {pack_tool.name!r} (pack {pack.name})")
                self.tools[pack_tool.name] = pack_tool
            for wf in pack.workflows:
                qualified = pack.qualified(wf)
                override = overrides.pop(qualified, None)
                if override is not None and not override.enabled:
                    continue
                policy = wf.approval
                if override is not None:
                    policy = policy.merged(
                        auto_approve=override.auto_approve, always_require=override.always_require
                    )
                wf = _replace_workflow(wf, name=qualified, approval=policy)
                unknown = [t for t in wf.tools if t not in self.tools]
                if unknown:
                    raise ValueError(f"workflow {qualified!r} allows unknown tools {unknown}")
                wf.approval.check_tools(self.tools[t] for t in wf.tools)
                self.workflows[qualified] = wf
                self._pack_of[qualified] = pack
        if overrides:
            raise ValueError(f"overrides for unknown workflows: {sorted(overrides)}")

        self.outbound = OutboundGateway(
            db=db,
            connectors=connectors,
            profile=profile,
            compliance=self.compliance,
            clock=self.clock,
        )
        self.gate = ToolGate(self.tools)
        self.router = Router(
            list(self.workflows.values()),
            db=db,
            classifier=classifier,
            is_enabled=self.is_workflow_enabled,
            tie_breaker=tie_breaker,
            primary_pack=self.primary_pack,
        )
        self.runtime = AgentRuntime(
            provider,
            self.gate,
            model=self.llm.model,
            max_tokens=self.llm.max_tokens,
            max_steps=self.llm.max_steps,
        )

    # ------------------------------------------------------------------ lifecycle
    async def setup(self) -> None:
        """Run each pack's ``setup`` hook (seed fake stores with sample data)."""
        for pack in self.packs:
            if pack.setup is not None:
                await pack.setup(self.connectors, self.data_dir or pack.data_dir)

    async def start(self) -> None:
        for connector in self.connectors.connectors():
            await connector.start(self.handle_event)

    async def stop(self) -> None:
        for connector in self.connectors.connectors():
            await connector.stop()

    # ------------------------------------------------------------- workflow switch
    def disabled_workflows(self) -> set[str]:
        """Workflows switched off at runtime (persisted in the ``core`` KV namespace)."""
        return set(self.db.kv(_STATE_NAMESPACE).get(_DISABLED_KEY, []))

    def is_workflow_enabled(self, name: str) -> bool:
        return name not in self.disabled_workflows()

    def set_workflow_enabled(self, name: str, enabled: bool, *, actor: str = "owner") -> None:
        """Switch a loaded workflow on or off without restarting. Routing, domain events
        and the scheduler skip disabled workflows; pending approvals stay decidable."""
        if name not in self.workflows:
            raise KeyError(f"unknown workflow {name!r}")
        disabled = self.disabled_workflows()
        if enabled:
            disabled.discard(name)
        else:
            disabled.add(name)
        self.db.kv(_STATE_NAMESPACE).set(_DISABLED_KEY, sorted(disabled))
        self.db.audit.record(
            actor,
            "workflow.enabled" if enabled else "workflow.disabled",
            subject=f"workflow:{name}",
        )

    # ------------------------------------------------------------------- inbound
    async def handle_event(self, event: Event) -> EngineResult:
        """Entry point for every event. Never raises for workflow failures."""
        log.info("event %s type=%s channel=%s", event.id, event.type, event.channel)
        if event.type != "message":
            results = await self._handle_domain_event(event)
            return results[0] if results else EngineResult(event_id=event.id)

        if event.contact is None or event.thread_id is None:
            log.warning("message event %s has no contact; ignored", event.id)
            return EngineResult(event_id=event.id)
        # One run at a time per thread: concurrent webhooks for the same conversation would
        # otherwise read the same history and race on the same bookings.
        async with self._serialized(event.thread_id):
            return await self._handle_message(event)

    @asynccontextmanager
    async def _serialized(self, key: str) -> AsyncIterator[None]:
        lock = self._thread_locks.setdefault(key, asyncio.Lock())
        self._thread_waiters[key] = self._thread_waiters.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self._thread_waiters[key] -= 1
            if not self._thread_waiters[key]:
                del self._thread_waiters[key]
                self._thread_locks.pop(key, None)

    async def _handle_message(self, event: Event) -> EngineResult:
        result = EngineResult(event_id=event.id)
        limit = self.compliance.max_inbound_chars
        if len(event.text) > limit:
            self.db.audit.record(
                "system",
                "inbound.truncated",
                subject=f"event:{event.id}",
                chars=len(event.text),
                limit=limit,
            )
            event = event.model_copy(update={"text": event.text[:limit] + TRUNCATION_MARK})
        assert event.contact is not None
        assert event.thread_id is not None
        contact = self.db.contacts.upsert(event.contact)
        self.db.threads.touch(event.thread_id, contact.id, event.channel)
        self.db.messages.add(event.thread_id, contact.id, "in", event.channel, event.text)
        # Remember the customer's language so proactive templates of every pack follow it.
        record_inbound_language(self.db, event.contact, event.text)

        consent = classify_consent(event.text, self.compliance)
        if consent is not None:
            result.consent = consent
            if consent == "opt_out":
                self.db.optouts.opt_out(contact.id, keyword=event.text.strip()[:40])
                reply = OPT_OUT_REPLY
            else:
                self.db.optouts.opt_in(contact.id)
                reply = OPT_IN_REPLY
            self.db.audit.record(
                "customer",
                f"consent.{consent}",
                subject=f"contact:{contact.id}",
                channel=event.channel,
            )
            result.reply = reply
            result.sends.append(
                await self.outbound.send(
                    event.contact,
                    reply,
                    channel=event.channel,
                    proactive=False,
                    thread_id=event.thread_id,
                    consent_reply=True,
                )
            )
            return result

        if self._over_budget(contact.id):
            return await self._throttle(event, contact.id, result)

        route = await self.router.route(event, now=self.clock.now())
        if route is None:
            self.db.audit.record("system", "event.unrouted", subject=f"event:{event.id}")
            return result
        self.db.threads.set_last_workflow(event.thread_id, route.workflow.name)
        result.route_reason = route.reason
        return await self.run_workflow(route.workflow, event, result=result)

    def _over_budget(self, contact_id: int) -> bool:
        since = self.clock.now() - timedelta(hours=1)
        runs = self.db.runs.count_for_contact_since(contact_id, since)
        return runs >= self.compliance.max_inbound_runs_per_contact_per_hour

    async def _throttle(self, event: Event, contact_id: int, result: EngineResult) -> EngineResult:
        """Over the per-contact run budget: no model run. Once per hour the customer gets a
        holding reply and the owner an alert; further messages are only stored."""
        assert event.contact is not None
        result.route_reason = "budget_exceeded"
        kv = self.db.kv(_STATE_NAMESPACE)
        now = self.clock.now()
        last = kv.get(f"{_BUDGET_NOTICE}{contact_id}")
        if last is not None and now - datetime.fromisoformat(last) < timedelta(hours=1):
            return result
        kv.set(f"{_BUDGET_NOTICE}{contact_id}", now.isoformat())
        self.db.audit.record(
            "system",
            "inbound.budget_exceeded",
            subject=f"contact:{contact_id}",
            channel=event.channel,
            limit=self.compliance.max_inbound_runs_per_contact_per_hour,
        )
        result.reply = HOLDING_REPLY
        result.sends.append(
            await self.outbound.send(
                event.contact,
                HOLDING_REPLY,
                channel=event.channel,
                proactive=False,
                thread_id=event.thread_id,
            )
        )
        await self.outbound.notify_owner(
            f"{event.contact.display} sent more than "
            f"{self.compliance.max_inbound_runs_per_contact_per_hour} messages in an hour; "
            "automatic replies to them are paused for now. Please check the conversation."
        )
        return result

    async def _handle_domain_event(self, event: Event) -> list[EngineResult]:
        matches = self.router.for_event_type(event.type)
        if not matches:
            self.db.audit.record(
                "system", "event.unrouted", subject=f"event:{event.id}", type=event.type
            )
            return []
        results = []
        for wf in matches:
            result = EngineResult(event_id=event.id, route_reason=f"event:{event.type}")
            results.append(await self.run_workflow(wf, event, result=result))
        return results

    async def run_scheduled(self, workflow_name: str, fired_at: datetime) -> EngineResult:
        """Run a scheduled workflow (called by :class:`karya.scheduler.Scheduler`)."""
        event = Event(
            type="schedule",
            channel="schedule",
            raw={"workflow": workflow_name, "fired_at": fired_at.isoformat()},
            received_at=self.clock.now(),
        )
        result = EngineResult(event_id=event.id, route_reason="schedule")
        return await self.run_workflow(self.workflows[workflow_name], event, result=result)

    # ------------------------------------------------------------------ workflows
    def tool_context(
        self,
        workflow: Workflow,
        *,
        contact: Contact | None,
        thread_id: str | None,
        channel: str | None,
        event: Event | None,
        run_id: int | None,
        sender_verified: bool | None = None,
    ) -> ToolContext:
        if sender_verified is None:
            sender_verified = event.sender_verified if event is not None else True
        pack = self._pack_of.get(workflow.name)
        return ToolContext(
            profile=self.profile,
            db=self.db,
            kv=self.db.kv(pack.name if pack else "core"),
            connectors=self.connectors,
            outbound=self.outbound,
            clock=self.clock,
            workflow=workflow.name,
            contact=contact,
            thread_id=thread_id,
            channel=channel,
            event=event,
            run_id=run_id,
            sender_verified=sender_verified,
        )

    async def run_workflow(
        self, workflow: Workflow, event: Event, *, result: EngineResult | None = None
    ) -> EngineResult:
        result = result or EngineResult(event_id=event.id)
        result.workflow = workflow.name
        contact_id = self.db.contacts.upsert(event.contact).id if event.contact else None
        run_id = self.db.runs.start(
            workflow.name,
            thread_id=event.thread_id,
            contact_id=contact_id,
            event_id=event.id,
            model=self.llm.model if workflow.uses_llm else None,
        )
        result.run_id = run_id
        if not event.sender_verified:
            # remembered so a run resumed after an approval stays restricted
            self.db.kv(_STATE_NAMESPACE).set(f"{_UNVERIFIED_RUN}{run_id}", True)
        ctx = self.tool_context(
            workflow,
            contact=event.contact,
            thread_id=event.thread_id,
            channel=event.channel if event.contact else None,
            event=event,
            run_id=run_id,
        )
        status: RunStatus = "completed"
        reply: str | None = None
        needs_owner = False
        try:
            if workflow.handler is not None:
                reply, approvals = await self._run_handler(workflow, ctx, event)
                result.approval_ids.extend(approvals)
            else:
                agent = await self.runtime.run(
                    ctx,
                    system=self._system_prompt(workflow),
                    messages=self._conversation(event),
                    allowed_tools=workflow.tools,
                    policy=workflow.approval,
                    max_steps=workflow.max_steps,
                )
                self.db.runs.save_transcript(
                    run_id, [m.model_dump(mode="json") for m in agent.messages]
                )
                status, reply, needs_owner = agent.status, agent.reply, agent.needs_owner
                result.approval_ids.extend(agent.approval_ids)
                self.db.runs.finish(run_id, status, stop_reason=agent.stop_reason)
        except Exception as exc:
            log.exception("workflow %s failed", workflow.name)
            self.db.runs.finish(run_id, "failed", error=f"{type(exc).__name__}: {redact(str(exc))}")
            result.status = "failed"
            return result
        if workflow.handler is not None:
            self.db.runs.finish(run_id, status)
        result.status = status
        result.reply = reply

        if reply and event.contact is not None and event.type == "message":
            outcome = await self.outbound.send(
                event.contact,
                reply,
                channel=event.channel,
                proactive=False,
                thread_id=event.thread_id,
                run_id=run_id,
                workflow=workflow.name,
            )
            result.sends.append(outcome)
            self.db.runs.add_step(run_id, "reply", event.channel, {"status": outcome.status})

        for approval_id in result.approval_ids:
            approval = self.db.approvals.get(approval_id)
            if approval is not None:
                await self.outbound.notify_owner(
                    f"Approval #{approval.id} needed ({approval.workflow}): {approval.summary}"
                )
        if needs_owner:
            await self.outbound.notify_owner(
                f"Run #{run_id} ({workflow.name}) ended with status '{status}'; please review."
            )
        return result

    async def _run_handler(
        self, workflow: Workflow, ctx: ToolContext, event: Event
    ) -> tuple[str | None, list[int]]:
        assert workflow.handler is not None
        approvals: list[int] = []
        run_id = ctx.run_id
        assert run_id is not None

        async def call_tool(name: str, raw_input: dict[str, Any]) -> ToolOutcome:
            outcome = await self.gate.call(
                ctx, name, raw_input, allowed=workflow.tools, policy=workflow.approval
            )
            if outcome.approval_id is not None:
                approvals.append(outcome.approval_id)
            self.db.runs.add_step(
                run_id,
                "tool",
                name,
                {
                    "input": raw_input,
                    "status": outcome.status,
                    "output": outcome.output,
                    "error": outcome.error,
                    "approval_id": outcome.approval_id,
                },
            )
            return outcome

        reply = await workflow.handler(
            WorkflowContext(tool_ctx=ctx, event=event, call_tool=call_tool)
        )
        return reply, approvals

    def _system_prompt(self, workflow: Workflow) -> str:
        pack = self._pack_of.get(workflow.name)
        persona = pack.persona if pack else f"You are the assistant for {self.profile.name}."
        return build_system_prompt(persona, self.profile, workflow)

    def _conversation(self, event: Event) -> list[ChatMessage]:
        """Thread history (oldest first) plus the current event as the final user turn."""
        messages: list[ChatMessage] = []
        if event.type == "message" and event.thread_id:
            # Only this contact's messages: a thread id is derived from data the sender
            # controls (e.g. email References), so never show one customer another's chat.
            contact_id = self.db.contacts.upsert(event.contact).id if event.contact else None
            history = self.db.messages.history(
                event.thread_id, self.history_limit, contact_id=contact_id
            )
            # the newest inbound message is the current event; it is added below
            if history and history[-1].direction == "in":
                history = history[:-1]
            for item in history:
                if item.direction == "in":
                    _append(messages, "user", wrap_untrusted(item.text))
                else:
                    _append(messages, "assistant", item.text)
            while messages and messages[0].role == "assistant":
                messages.pop(0)
            name = event.contact.name if event.contact else None
            current = (
                f"{turn_header(self.profile.local(self.clock.now()), event.channel, name)}"
                f"\n{wrap_untrusted(event.text)}"
            )
        else:
            import json

            current = (
                f"[karya] Event '{event.type}' at "
                f"{self.profile.local(self.clock.now()):%A %Y-%m-%d %H:%M}.\n"
                + wrap_untrusted(
                    json.dumps(event.raw, ensure_ascii=False, default=str),
                    source="event",
                    tag="tool_output",
                )
            )
        _append(messages, "user", current)
        return messages

    # ------------------------------------------------------------------ approvals
    def pending_approvals(self) -> list[Approval]:
        return self.db.approvals.list_all(status="pending")

    async def approve(
        self,
        approval_id: int,
        *,
        actor: str = "owner",
        edited_input: dict[str, Any] | None = None,
        note: str | None = None,
    ) -> Approval:
        """Approve (optionally with edited input) and execute the proposed tool call."""
        approval, tool, workflow = self._load_pending(approval_id)
        final_input = edited_input if edited_input is not None else approval.proposed_input
        try:
            args = tool.parse(final_input)
        except Exception as exc:
            raise ApprovalError(f"edited input is invalid: {exc}") from exc
        if not self.db.approvals.claim(approval_id):
            raise ApprovalError(f"approval #{approval_id} was already decided")

        ctx = self._approval_context(approval, workflow)
        outcome = await self.gate.execute(ctx, tool, args, actor=actor)
        status: ApprovalStatus = "executed" if outcome.status == "ok" else "failed"
        decided = self.db.approvals.resolve(
            approval_id,
            status,
            decided_by=actor,
            final_input=args.model_dump(mode="json"),
            note=note,
            result=outcome.output if outcome.status == "ok" else outcome.error,
        )
        self.db.audit.record(
            actor,
            "approval.approved",
            subject=f"approval:{approval_id}",
            tool=tool.name,
            edited=decided.edited,
            outcome=outcome.status,
        )
        await self._after_decision(decided, workflow, outcome_text=outcome.model_text())
        return decided

    async def reject(
        self, approval_id: int, *, actor: str = "owner", note: str | None = None
    ) -> Approval:
        _, tool, workflow = self._load_pending(approval_id)
        if not self.db.approvals.claim(approval_id):
            raise ApprovalError(f"approval #{approval_id} was already decided")
        decided = self.db.approvals.resolve(approval_id, "rejected", decided_by=actor, note=note)
        self.db.audit.record(
            actor, "approval.rejected", subject=f"approval:{approval_id}", tool=tool.name
        )
        await self._after_decision(
            decided, workflow, outcome_text=f"REJECTED by the owner. Note: {note or '-'}"
        )
        return decided

    def _load_pending(self, approval_id: int) -> tuple[Approval, AnyTool, Workflow]:
        approval = self.db.approvals.get(approval_id)
        if approval is None:
            raise ApprovalError(f"no approval #{approval_id}")
        if approval.status != "pending":
            raise ApprovalError(f"approval #{approval_id} is already {approval.status}")
        tool = self.tools.get(approval.tool)
        workflow = self.workflows.get(approval.workflow)
        if tool is None or workflow is None:
            raise ApprovalError(f"approval #{approval_id} refers to an unloaded tool/workflow")
        return approval, tool, workflow

    def _approval_context(self, approval: Approval, workflow: Workflow) -> ToolContext:
        contact = None
        if approval.contact_id is not None:
            record = self.db.contacts.get(approval.contact_id)
            contact = record.to_contact() if record else None
        channel = self.db.threads.channel(approval.thread_id) if approval.thread_id else None
        return self.tool_context(
            workflow,
            contact=contact,
            thread_id=approval.thread_id,
            channel=channel,
            event=None,
            run_id=approval.run_id,
            sender_verified=approval.run_id is None
            or not self.db.kv(_STATE_NAMESPACE).get(f"{_UNVERIFIED_RUN}{approval.run_id}"),
        )

    async def _after_decision(
        self, approval: Approval, workflow: Workflow, *, outcome_text: str
    ) -> None:
        if approval.run_id is None:
            return
        self.db.runs.add_step(
            approval.run_id,
            "approval",
            approval.tool,
            {
                "approval_id": approval.id,
                "status": approval.status,
                "edited": approval.edited,
            },
        )
        if workflow.resume_after_approval and workflow.uses_llm:
            try:
                await self._resume(approval, workflow, outcome_text)
            except Exception as exc:
                # The decision itself already succeeded; a failed follow-up must not undo it.
                log.exception("resuming run %s failed", approval.run_id)
                self.db.runs.finish(
                    approval.run_id, "failed", error=f"resume: {type(exc).__name__}"
                )

    async def _resume(self, approval: Approval, workflow: Workflow, outcome_text: str) -> None:
        """Continue the original agent run with the owner's decision as new input."""
        assert approval.run_id is not None
        run = self.db.runs.get(approval.run_id)
        if run is None or not run.transcript:
            return
        messages = [ChatMessage.model_validate(m) for m in run.transcript]
        note = (
            f"[karya] Owner decision on approval #{approval.id} ({approval.tool}): "
            f"{approval.status}. Result: {outcome_text}\nIf the customer should be told "
            "something now, write that message; otherwise reply with exactly NO_REPLY."
        )
        _append(messages, "user", note)
        ctx = self._approval_context(approval, workflow)
        agent = await self.runtime.run(
            ctx,
            system=self._system_prompt(workflow),
            messages=messages,
            allowed_tools=workflow.tools,
            policy=workflow.approval,
            max_steps=workflow.max_steps,
        )
        self.db.runs.save_transcript(
            approval.run_id, [m.model_dump(mode="json") for m in agent.messages]
        )
        self.db.runs.finish(approval.run_id, agent.status, stop_reason=agent.stop_reason)
        reply = (agent.reply or "").strip()
        if reply and reply != "NO_REPLY" and ctx.contact is not None and ctx.channel is not None:
            await self.outbound.send(
                ctx.contact,
                reply,
                channel=ctx.channel,
                proactive="auto",  # the owner may decide hours later
                thread_id=ctx.thread_id,
                run_id=approval.run_id,
                workflow=workflow.name,
            )


def _primary_pack(profile: BusinessProfile, packs: Sequence[Pack]) -> str | None:
    """The pack for the business this deployment runs: the only pack, or the one whose
    name matches ``business.type`` (e.g. ``type: clinic``). Used as a routing tie-break
    when several packs are loaded (mainly in tests)."""
    if len(packs) == 1:
        return packs[0].name
    wanted = profile.type.strip().lower().replace(" ", "_")
    for pack in packs:
        if pack.name == wanted:
            return pack.name
    return None


def _append(messages: list[ChatMessage], role: str, text: str) -> None:
    """Append a text turn, merging with the previous turn when roles repeat."""
    if messages and messages[-1].role == role and messages[-1].provider_raw is None:
        messages[-1].content.append(TextBlock(text=text))
        return
    messages.append(
        ChatMessage(role="user" if role == "user" else "assistant", content=[TextBlock(text=text)])
    )


def _replace_workflow(wf: Workflow, **changes: Any) -> Workflow:
    from dataclasses import replace

    return replace(wf, **changes)
