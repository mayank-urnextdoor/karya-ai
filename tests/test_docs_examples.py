"""Keep the code in PACK_AUTHORING.md honest: it must define a working pack."""

from __future__ import annotations

import re
from pathlib import Path

from conftest import START
from karya.bootstrap import default_registry
from karya.clock import FakeClock
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.pack import Pack
from karya.profile import BusinessProfile
from karya.storage import Database

DOC = Path(__file__).parents[1] / "PACK_AUTHORING.md"


def _minimal_example() -> str:
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## Minimal example", 1)[1]
    match = re.search(r"```python\n(.*?)```", section, re.S)
    assert match is not None
    return match.group(1)


async def test_minimal_pack_example_runs() -> None:
    namespace: dict[str, object] = {"__name__": "karya_bakery_example", "__file__": str(DOC)}
    exec(compile(_minimal_example(), "PACK_AUTHORING.md", "exec"), namespace)
    pack = namespace["PACK"]
    assert isinstance(pack, Pack)

    clock = FakeClock(START)
    provider = ScriptedProvider(
        [
            {"tool_calls": [{"name": "price_of", "input": {"item": "Chocolate Cake"}}]},
            {"text": "A chocolate cake is Rs 650."},
        ]
    )
    engine = Engine(
        profile=BusinessProfile(name="Demo Bakery", services={"menu": {"chocolate cake": 650}}),
        packs=[pack],
        db=Database(":memory:", clock=clock),
        provider=provider,
        connectors=default_registry(clock),
        clock=clock,
    )
    result = await engine.handle_event(
        Event(channel="whatsapp", contact=Contact(phone="+911"), text="chocolate cake price?")
    )
    assert result.workflow == "bakery.menu"
    assert '"price_inr": 650' in provider.requests[1].messages[-1].content[0].content  # type: ignore[union-attr]
    assert result.reply == "A chocolate cake is Rs 650."
