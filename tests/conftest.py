from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from karya.approvals import ApprovalPolicy
from karya.bootstrap import default_registry
from karya.clock import FakeClock
from karya.connectors.base import ConnectorRegistry
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import Pack
from karya.profile import BusinessProfile, ComplianceSettings, LLMSettings
from karya.storage import Database
from karya.tools import ToolContext, ToolError, tool
from karya.workflows import Workflow, on_event, on_message, on_schedule

# Monday 7 Dec 2026, 10:00 IST
START = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
CUSTOMER = Contact(phone="+919000000101", name="Priya")
OWNER = Contact(phone="+919000000000", name="Owner")


class EchoIn(BaseModel):
    text: str


class NotifyIn(BaseModel):
    phone: str
    text: str


class ChargeIn(BaseModel):
    amount_inr: int


@tool(risk="read")
async def lookup(ctx: ToolContext, args: EchoIn) -> dict[str, str]:
    """Look something up."""
    if args.text == "boom":
        raise ToolError("nothing found")
    return {"found": args.text.upper()}


@tool(risk="write")
async def note(ctx: ToolContext, args: EchoIn) -> dict[str, str]:
    """Write a note to the pack's KV store."""
    ctx.kv.set("note", args.text)
    return {"saved": args.text}


@tool(risk="send", summary=lambda a: f"notify {a.phone}: {a.text}")
async def notify(ctx: ToolContext, args: NotifyIn) -> dict[str, str]:
    """Send a proactive notification."""
    outcome = await ctx.outbound.send(
        Contact(phone=args.phone),
        args.text,
        channel="whatsapp",
        proactive=True,
        run_id=ctx.run_id,
        workflow=ctx.workflow,
    )
    return {"status": outcome.status}


@tool(risk="money")
async def charge(ctx: ToolContext, args: ChargeIn) -> dict[str, int]:
    """Charge the customer."""
    return {"charged": args.amount_inr}


async def _scheduled(wf: Any) -> None:
    await wf.call_tool("notify", {"phone": CUSTOMER.phone, "text": "scheduled hello"})


def make_pack(**workflow_overrides: Any) -> Pack:
    workflows = [
        Workflow(
            name="support",
            description="General support",
            trigger=on_message(keywords=["help", "order"], intents=["support"], priority=5),
            tools=("lookup", "note", "notify", "charge", "escalate_to_owner"),
            instructions="Help the customer.",
            **workflow_overrides,
        ),
        Workflow(
            name="faq",
            description="Questions",
            trigger=on_message(keywords=["timings", "fees"], default=True),
            tools=("lookup",),
        ),
        Workflow(
            name="email_only",
            description="Only on email",
            trigger=on_message(keywords=["invoice"], channels=["email"], priority=99),
            tools=(),
        ),
        Workflow(
            name="evening",
            description="Daily at 18:00",
            trigger=on_schedule("0 18 * * *"),
            tools=("notify",),
            approval=ApprovalPolicy.auto("notify"),
            handler=_scheduled,
        ),
        Workflow(
            name="followup",
            description="After an order",
            trigger=on_event("order.completed"),
            tools=("notify",),
            handler=_scheduled,
        ),
    ]
    return Pack(
        name="testpack",
        title="Test pack",
        description="Used by the test-suite",
        persona="You are a test assistant.",
        tools=(lookup, note, notify, charge),
        workflows=tuple(workflows),
        root=Path(__file__).parent,
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(START)


@pytest.fixture
def profile() -> BusinessProfile:
    return BusinessProfile(
        name="Test Shop",
        hours={d: ["10:00-13:00", "17:00-20:00"] for d in ("mon", "tue", "wed", "thu", "fri")},
        services={"appointment_minutes": 20},
        owner=OWNER,
    )


@pytest.fixture
def db(clock: FakeClock) -> Iterator[Database]:
    database = Database(":memory:", clock=clock)
    yield database
    database.close()


@pytest.fixture
def registry(clock: FakeClock) -> ConnectorRegistry:
    return default_registry(clock)


@pytest.fixture
def provider() -> ScriptedProvider:
    return ScriptedProvider()


EngineFactory = Callable[..., Engine]


@pytest.fixture
def make_engine(
    profile: BusinessProfile,
    db: Database,
    registry: ConnectorRegistry,
    clock: FakeClock,
    provider: ScriptedProvider,
) -> EngineFactory:
    def factory(pack: Pack | None = None, **kwargs: Any) -> Engine:
        kwargs.setdefault("compliance", ComplianceSettings())
        kwargs.setdefault("llm", LLMSettings(model="scripted", max_steps=4))
        return Engine(
            profile=profile,
            packs=[pack or make_pack()],
            db=db,
            provider=provider,
            connectors=registry,
            clock=clock,
            **kwargs,
        )

    return factory


def message(
    text: str, clock: FakeClock, contact: Contact = CUSTOMER, channel: str = "whatsapp"
) -> Event:
    return Event(channel=channel, contact=contact, text=text, received_at=clock.now())


def sent_texts(registry: ConnectorRegistry, channel: str = "whatsapp") -> list[str]:
    connector = registry.get(channel)
    return [s.message.text for s in connector.sent]  # type: ignore[attr-defined]
