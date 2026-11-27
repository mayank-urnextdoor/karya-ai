"""Helpers for testing packs and workflows offline (shipped with karya, used by its tests).

Typical pack test::

    from karya.testing import build_test_engine, call, last_tool_result, reply, say, sent_texts

    NEHA = Contact(phone="+919000000401", name="Neha")  # owns ORD-1042 in the sample data

    async def test_order_status() -> None:
        engine = await build_test_engine(packs=["retail"])
        engine.provider.queue(
            call("retail_order_status", order_id="ORD-1042"), reply("On its way.")
        )
        result = await say(engine, "where is ORD-1042?", contact=NEHA)
        assert result.workflow == "retail.orders"
        assert "out_for_delivery" in last_tool_result(engine.provider)
        assert sent_texts(engine, contact=NEHA) == ["On its way."]

Everything runs on a :class:`~karya.clock.FakeClock`, an in-memory database, the recording
fake connectors and a :class:`~karya.llm.scripted.ScriptedProvider`, so tests need no
network and no API key.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.engine import Engine, EngineResult
from karya.events import Contact, Event
from karya.llm.base import ChatMessage, ToolResultBlock
from karya.llm.scripted import ScriptedProvider
from karya.models import RunRecord
from karya.pack import Pack, get_pack
from karya.profile import KaryaConfig, WorkflowOverride, load_config
from karya.storage import Database

__all__ = [
    "DEFAULT_START",
    "TEST_CUSTOMER",
    "build_test_engine",
    "call",
    "calls",
    "last_tool_result",
    "reply",
    "say",
    "scripted",
    "sent_texts",
    "tool_result_json",
    "tool_results",
    "unwrap_tool_output",
]

DEFAULT_START = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
"""Monday 7 December 2026, 10:00 in Asia/Kolkata: inside typical opening hours."""

TEST_CUSTOMER = Contact(phone="+919000000999", name="Test Customer")


# ------------------------------------------------------------------- scripted model turns
def call(name: str, /, **tool_input: Any) -> dict[str, Any]:
    """A scripted model turn that calls one tool: ``call("find_free_slots", day="...")``."""
    return {"tool_calls": [{"name": name, "input": tool_input}]}


def calls(*tool_calls: tuple[str, Mapping[str, Any]]) -> dict[str, Any]:
    """A scripted model turn that calls several tools in parallel."""
    return {"tool_calls": [{"name": name, "input": dict(args)} for name, args in tool_calls]}


def reply(text: str) -> dict[str, Any]:
    """A scripted model turn that ends with ``text`` as the reply."""
    return {"text": text}


def scripted(*turns: dict[str, Any]) -> ScriptedProvider:
    """A :class:`ScriptedProvider` with ``turns`` queued (see :func:`call`, :func:`reply`)."""
    return ScriptedProvider(turns)


# ------------------------------------------------------------------------ tool results
def unwrap_tool_output(content: str) -> str:
    """Strip the ``<tool_output source="...">`` wrapper the runtime adds around results."""
    if content.startswith("<tool_output") and content.endswith("</tool_output>"):
        return content.split("\n", 1)[1].rsplit("\n", 1)[0]
    return content


def _messages_of(source: ScriptedProvider | RunRecord | Iterable[ChatMessage]) -> list[Any]:
    if isinstance(source, ScriptedProvider):
        # each request ends with the turn holding the results of the previous tool calls
        return [request.messages[-1] for request in source.requests if request.messages]
    if isinstance(source, RunRecord):
        return [ChatMessage.model_validate(m) for m in source.transcript]
    return list(source)


def tool_results(
    source: ScriptedProvider | RunRecord | Iterable[ChatMessage], *, unwrap: bool = True
) -> list[str]:
    """Every tool result the model saw, oldest first.

    ``source`` is the scripted provider (what was sent to the "model"), a stored
    :class:`~karya.models.RunRecord` (``engine.db.runs.get(run_id)``) or a list of
    :class:`~karya.llm.base.ChatMessage`. Results are unwrapped from their
    ``<tool_output>`` tags unless ``unwrap=False``.
    """
    seen: list[str] = []
    for message in _messages_of(source):
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                seen.append(unwrap_tool_output(block.content) if unwrap else block.content)
    return seen


def last_tool_result(source: ScriptedProvider | RunRecord | Iterable[ChatMessage]) -> str:
    """The most recent tool result (raises ``AssertionError`` if there is none)."""
    results = tool_results(source)
    assert results, "no tool result was sent to the model"
    return results[-1]


def tool_result_json(
    source: ScriptedProvider | RunRecord | Iterable[ChatMessage], index: int = -1
) -> Any:
    """A tool result parsed as JSON (``index`` as for :func:`tool_results`)."""
    return json.loads(tool_results(source)[index])


# ----------------------------------------------------------------------------- engines
async def build_test_engine(
    packs: Sequence[str | Pack] = ("clinic",),
    *,
    clock: FakeClock | None = None,
    provider: ScriptedProvider | None = None,
    config: KaryaConfig | None = None,
    workflow_overrides: Mapping[str, WorkflowOverride] | None = None,
    setup: bool = True,
) -> Engine:
    """An offline engine for ``packs`` with seeded stores.

    The business profile comes from ``config`` or the first pack's ``karya.yaml``. The
    engine uses a :class:`FakeClock` (default :data:`DEFAULT_START`), an in-memory
    database, the recording fake connectors (``engine.connectors.get("whatsapp").sent``)
    and a :class:`ScriptedProvider` (``engine.provider``; queue turns on it).
    """
    if not packs:
        raise ValueError("build_test_engine needs at least one pack")
    resolved = [p if isinstance(p, Pack) else get_pack(p) for p in packs]
    clock = clock or FakeClock(DEFAULT_START)
    base = resolved[0]
    cfg = (config or load_config(base.profile_template)).model_copy(deep=True)
    cfg.packs = [p.name for p in resolved]
    cfg.workflows.update(workflow_overrides or {})
    engine = build_engine(
        cfg,
        base_dir=base.root,
        provider=provider or ScriptedProvider(),
        clock=clock,
        db=Database(":memory:", clock=clock),
        connectors=default_registry(clock),
    )
    if setup:
        await engine.setup()
    return engine


async def say(
    engine: Engine,
    text: str,
    *,
    contact: Contact = TEST_CUSTOMER,
    channel: str = "whatsapp",
    **event_fields: Any,
) -> EngineResult:
    """Deliver an inbound customer message to ``engine`` at the engine clock's time."""
    event = Event(
        channel=channel,
        contact=contact,
        text=text,
        received_at=engine.clock.now(),
        **event_fields,
    )
    return await engine.handle_event(event)


def sent_texts(
    engine: Engine, channel: str = "whatsapp", *, contact: Contact | None = None
) -> list[str]:
    """Texts the fake connector for ``channel`` delivered (optionally to one contact)."""
    connector = engine.connectors.get(channel)
    sent = getattr(connector, "sent", None)
    if sent is None:
        raise TypeError(f"connector {channel!r} does not record sends (not a fake)")
    return [
        s.message.text
        for s in sent
        if contact is None
        or (contact.phone and s.contact.phone == contact.phone)
        or (contact.email and s.contact.email == contact.email)
    ]
