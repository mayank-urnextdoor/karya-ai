"""The shipped ``karya.testing`` helpers."""

from __future__ import annotations

import pytest

from karya.clock import FakeClock
from karya.llm.base import ChatMessage, ToolResultBlock
from karya.profile import WorkflowOverride
from karya.testing import (
    DEFAULT_START,
    TEST_CUSTOMER,
    build_test_engine,
    call,
    calls,
    last_tool_result,
    reply,
    say,
    scripted,
    sent_texts,
    tool_result_json,
    tool_results,
    unwrap_tool_output,
)


def test_turn_builders() -> None:
    assert call("find_free_slots", day="2026-12-08") == {
        "tool_calls": [{"name": "find_free_slots", "input": {"day": "2026-12-08"}}]
    }
    assert calls(("a", {"x": 1}), ("b", {})) == {
        "tool_calls": [{"name": "a", "input": {"x": 1}}, {"name": "b", "input": {}}]
    }
    assert reply("done") == {"text": "done"}
    assert scripted(reply("a"), reply("b")).remaining == 2


def test_unwrap_tool_output() -> None:
    wrapped = '<tool_output source="lookup">\n{"found": "X"}\n</tool_output>'
    assert unwrap_tool_output(wrapped) == '{"found": "X"}'
    assert unwrap_tool_output("ERROR: nope") == "ERROR: nope"


async def test_build_test_engine_say_and_tool_results() -> None:
    engine = await build_test_engine(packs=["clinic"])
    assert engine.clock.now() == DEFAULT_START
    assert [p.name for p in engine.packs] == ["clinic"]
    assert await engine.connectors.sheets.headers("appointments")  # seeded
    provider = engine.provider
    provider.queue(  # type: ignore[attr-defined]
        call("find_free_slots", day="2026-12-08"), reply("10:00 and 10:20 are free.")
    )
    result = await say(engine, "I want to book an appointment tomorrow")
    assert result.workflow == "clinic.booking"
    assert sent_texts(engine) == ["10:00 and 10:20 are free."]
    assert sent_texts(engine, contact=TEST_CUSTOMER) == ["10:00 and 10:20 are free."]
    slots = tool_result_json(provider)  # type: ignore[arg-type]
    assert slots["day"] == "2026-12-08" and slots["slots"][:2] == ["10:00", "10:20"]
    assert last_tool_result(provider) == tool_results(provider)[-1]  # type: ignore[arg-type]
    # the stored run transcript gives the same results
    run = engine.db.runs.get(result.run_id or 0)
    assert run is not None
    assert tool_results(run) == tool_results(provider)  # type: ignore[arg-type]
    assert tool_results(run, unwrap=False)[0].startswith("<tool_output")


async def test_build_test_engine_options() -> None:
    clock = FakeClock(DEFAULT_START)
    engine = await build_test_engine(
        packs=["salon", "clinic"],
        clock=clock,
        workflow_overrides={"clinic.feedback": WorkflowOverride(enabled=False)},
        setup=False,
    )
    assert engine.clock is clock
    assert "clinic.feedback" not in engine.workflows
    assert not engine.connectors.has_store("sheets")  # setup skipped
    with pytest.raises(ValueError, match="at least one pack"):
        await build_test_engine(packs=[])

    class Real:
        name = "real"

    engine.connectors._connectors["real"] = Real()  # type: ignore[assignment]
    with pytest.raises(TypeError, match="does not record sends"):
        sent_texts(engine, "real")


def test_last_tool_result_needs_one() -> None:
    with pytest.raises(AssertionError, match="no tool result"):
        last_tool_result([ChatMessage.user_text("hi")])
    messages = [ChatMessage(role="user", content=[ToolResultBlock(tool_call_id="1", content="a")])]
    assert last_tool_result(messages) == "a"


async def test_module_docstring_example() -> None:
    """The example in ``karya.testing``'s docstring stays true."""
    from karya.events import Contact

    neha = Contact(phone="+919000000401", name="Neha")
    engine = await build_test_engine(packs=["retail"])
    engine.provider.queue(  # type: ignore[attr-defined]
        call("retail_order_status", order_id="ORD-1042"), reply("On its way.")
    )
    result = await say(engine, "where is ORD-1042?", contact=neha)
    assert result.workflow == "retail.orders"
    assert "out_for_delivery" in last_tool_result(engine.provider)  # type: ignore[arg-type]
    assert sent_texts(engine, contact=neha) == ["On its way."]
