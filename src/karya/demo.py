"""Offline, deterministic replays of a pack's demo conversations.

A demo script (``<pack>/demos/<name>.yaml``) is a list of steps run against a fresh
in-memory engine with a :class:`~karya.clock.FakeClock` and a
:class:`~karya.llm.scripted.ScriptedProvider`::

    title: English - booking and a medical question
    start: "2026-12-07T10:00:00+05:30"
    channel: whatsapp
    customer: {name: Priya Sharma, phone: "+919000000101"}
    steps:
      - say: "What are your timings?"          # customer message
        model:                                  # scripted model turns for this step
          - text: "We are open ..."
      - approve: latest                         # owner decision (or: reject / edit)
        edit: {draft_reply: "..."}
      - at: "2026-12-07T18:00:00+05:30"         # move the clock and tick the scheduler
      - emit: {type: appointment.completed, raw: {appointment_id: apt_0001}}

Every scripted model turn must be consumed by its step; otherwise the replay fails.
That keeps demo scripts honest when tools or routing change.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.connectors.fakes import SentMessage
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider, ScriptedTurn
from karya.pack import Pack
from karya.profile import load_config
from karya.scheduler import Scheduler
from karya.storage import Database

__all__ = ["DemoError", "DemoResult", "DemoScript", "DemoStep", "load_demo", "run_demo"]


class DemoError(RuntimeError):
    pass


class EmitSpec(BaseModel):
    type: str
    raw: dict[str, Any] = Field(default_factory=dict)


class DemoStep(BaseModel):
    say: str | None = None
    model: list[ScriptedTurn] = Field(default_factory=list)
    approve: int | Literal["latest"] | None = None
    reject: int | Literal["latest"] | None = None
    edit: dict[str, Any] | None = None
    note: str | None = None
    at: datetime | None = None
    emit: EmitSpec | None = None


class DemoScript(BaseModel):
    title: str
    description: str = ""
    start: datetime
    channel: str = "whatsapp"
    customer: Contact
    steps: list[DemoStep]


def load_demo(path: Path) -> DemoScript:
    return DemoScript.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@dataclass
class DemoResult:
    script: DemoScript
    engine: Engine
    lines: list[str] = field(default_factory=list)
    sent: list[SentMessage] = field(default_factory=list)

    @property
    def transcript(self) -> str:
        return "\n".join(self.lines)


async def run_demo(
    pack: Pack, script: DemoScript, *, echo: Callable[[str], None] | None = None
) -> DemoResult:
    config = load_config(pack.profile_template)
    clock = FakeClock(script.start)
    provider = ScriptedProvider()
    sent_log: list[SentMessage] = []
    registry = default_registry(clock, on_send=sent_log.append)
    engine = build_engine(
        config,
        base_dir=pack.root,
        provider=provider,
        clock=clock,
        db=Database(":memory:", clock=clock),
        connectors=registry,
    )
    await engine.setup()
    await engine.start()
    scheduler = Scheduler(engine, clock=clock)
    result = DemoResult(script=script, engine=engine, sent=sent_log)
    owner_key = engine.profile.owner.key
    pad = " " * 19

    def emit(line: str) -> None:
        result.lines.append(line)
        if echo is not None:
            echo(line)

    def stamp() -> str:
        return f"[{engine.profile.local(clock.now()):%a %d %b %H:%M}]"

    async def flush(sent_before: int, run_before: int) -> None:
        for run in sorted(engine.db.runs.list_all(limit=1000), key=lambda r: r.id):
            if run.id <= run_before:
                continue
            for step in engine.db.runs.steps(run.id):
                if step.kind != "tool":
                    continue
                status = step.payload.get("status")
                if step.payload.get("approval_id"):
                    status = f"approval #{step.payload['approval_id']} pending"
                elif status != "ok":
                    status = f"{status}: {step.payload.get('error')}"
                args = _compact(step.payload.get("input", {}))
                emit(f"{pad}tool {step.name} {args} -> {status}")
        for item in sent_log[sent_before:]:
            who = "owner" if item.contact.key == owner_key else item.contact.display
            emit(f"{stamp()} karya -> {who} ({_channel(item)}): {item.message.text}")

    def last_run_id() -> int:
        runs = engine.db.runs.list_all(limit=1)
        return runs[0].id if runs else 0

    emit(f"# {script.title}")
    for number, step in enumerate(script.steps, start=1):
        provider.queue(*step.model)
        sent_before, run_before = len(sent_log), last_run_id()
        if step.at is not None:
            clock.set(step.at)
            emit(f"{stamp()} (clock moves; scheduler ticks)")
            for fired in await scheduler.tick():
                emit(f"{pad}scheduler fired {fired.workflow} -> {fired.status}")
        if step.say is not None:
            emit(f"{stamp()} {script.customer.display}: {step.say}")
            event = Event(
                channel=script.channel,
                contact=script.customer,
                text=step.say,
                received_at=clock.now(),
            )
            outcome = await engine.handle_event(event)
            if outcome.consent:
                emit(f"{pad}consent: {outcome.consent}")
            elif outcome.workflow:
                emit(f"{pad}route -> {outcome.workflow} ({outcome.route_reason})")
        if step.emit is not None:
            emit(f"{stamp()} event {step.emit.type} {_compact(step.emit.raw)}")
            await engine.handle_event(
                Event(
                    type=step.emit.type,
                    channel="system",
                    raw=step.emit.raw,
                    received_at=clock.now(),
                )
            )
        for decision, target in (("approve", step.approve), ("reject", step.reject)):
            if target is None:
                continue
            approval_id = _resolve(engine, target)
            if decision == "approve":
                edited = None
                if step.edit is not None:
                    pending = engine.db.approvals.get(approval_id)
                    assert pending is not None
                    edited = {**pending.proposed_input, **step.edit}
                emit(
                    f"{stamp()} owner approves #{approval_id}"
                    + (f" with edits {_compact(step.edit)}" if step.edit else "")
                )
                done = await engine.approve(approval_id, edited_input=edited, note=step.note)
            else:
                emit(f"{stamp()} owner rejects #{approval_id}")
                done = await engine.reject(approval_id, note=step.note)
            detail = f" {_compact(done.result)}" if done.result is not None else ""
            emit(f"{pad}approval #{approval_id} -> {done.status}{detail}")
        await flush(sent_before, run_before)
        if provider.remaining:
            raise DemoError(f"step {number}: {provider.remaining} scripted model turn(s) unused")
    return result


def _resolve(engine: Engine, target: int | Literal["latest"]) -> int:
    if target != "latest":
        return target
    pending = engine.pending_approvals()
    if not pending:
        raise DemoError("no pending approval to decide")
    return pending[-1].id


def _channel(item: SentMessage) -> str:
    return item.provider_message_id.split("-")[0]


def _compact(value: Any) -> str:
    import json

    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 140 else text[:137] + "..."
