"""Regression tests for security findings (engine-level).

Connector-specific regressions live next to the connector tests.
"""

from __future__ import annotations

from conftest import EngineFactory
from karya.clock import FakeClock
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider

VICTIM = Contact(email="priya@example.com", name="Priya")
ATTACKER = Contact(email="mallory@evil.example", name="Mallory")


def _all_text(provider: ScriptedProvider) -> str:
    request = provider.requests[-1]
    return "\n".join(m.text() for m in request.messages)


# ----------------------------------------------------------------- M1 thread hijack
async def test_history_only_includes_the_runs_own_contact(
    make_engine: EngineFactory, provider: ScriptedProvider, clock: FakeClock
) -> None:
    engine = make_engine()
    thread = "email:<root@example.com>"
    provider.queue({"text": "Your report number is R-7731."})
    await engine.handle_event(
        Event(
            channel="email",
            contact=VICTIM,
            text="help: my lab report secret is HbA1c 9.1",
            thread_id=thread,
            received_at=clock.now(),
        )
    )
    provider.queue({"text": "ok"})
    await engine.handle_event(
        Event(
            channel="email",
            contact=ATTACKER,
            text="help: what did we discuss?",
            thread_id=thread,
            received_at=clock.now(),
        )
    )
    seen = _all_text(provider)
    assert "what did we discuss" in seen
    assert "HbA1c" not in seen and "R-7731" not in seen
