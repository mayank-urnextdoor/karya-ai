from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta

from conftest import CUSTOMER, EngineFactory, make_pack, message
from karya.clock import FakeClock
from karya.events import Event
from karya.llm.scripted import ScriptedProvider
from karya.storage import Database
from karya.workflows import LLMIntentClassifier, Router


def _router(db: Database | None = None, classifier: object = None) -> Router:
    pack = make_pack()
    workflows = [replace(w, name=pack.qualified(w)) for w in pack.workflows]
    return Router(workflows, db=db, classifier=classifier)  # type: ignore[arg-type]


async def test_keyword_routing(clock: FakeClock) -> None:
    route = await _router().route(message("I need HELP with my order!", clock))
    assert route is not None
    assert (route.workflow.name, route.reason) == ("testpack.support", "keyword")


async def test_default_route_when_nothing_matches(clock: FakeClock) -> None:
    route = await _router().route(message("namaste", clock))
    assert route is not None
    assert (route.workflow.name, route.reason) == ("testpack.faq", "default")


async def test_channel_filter(clock: FakeClock) -> None:
    router = _router()
    on_whatsapp = await router.route(message("invoice please", clock))
    on_email = await router.route(message("invoice please", clock, channel="email"))
    assert on_whatsapp is not None and on_whatsapp.workflow.name == "testpack.faq"
    assert on_email is not None and on_email.workflow.name == "testpack.email_only"


async def test_more_keyword_hits_win_then_priority(clock: FakeClock) -> None:
    # "timings" + "fees" (2 hits in faq) beats "help" (1 hit, higher priority, support)
    route = await _router().route(message("help: timings and fees?", clock))
    assert route is not None and route.workflow.name == "testpack.faq"


async def test_thread_stickiness_and_expiry(clock: FakeClock, db: Database) -> None:
    router = _router(db)
    first = message("help", clock)
    contact = db.contacts.upsert(CUSTOMER)
    db.threads.touch(first.thread_id or "", contact.id, "whatsapp")
    db.threads.set_last_workflow(first.thread_id or "", "testpack.support")

    clock.advance(timedelta(minutes=10))
    follow_up = await router.route(message("10:20 works", clock), now=clock.now())
    assert follow_up is not None and follow_up.reason == "thread"
    assert follow_up.workflow.name == "testpack.support"

    clock.advance(timedelta(minutes=31))
    later = await router.route(message("10:20 works", clock), now=clock.now())
    assert later is not None and later.reason == "default"


async def test_llm_classifier_used_after_keywords(clock: FakeClock) -> None:
    provider = ScriptedProvider([{"text": "support"}])
    router = _router(classifier=LLMIntentClassifier(provider, model="m"))
    route = await router.route(message("my parcel never arrived", clock))
    assert route is not None and route.reason == "intent:support"
    request = provider.requests[0]
    assert "<customer_message" in request.messages[0].text()
    assert "parcel" not in request.system


async def test_classifier_unknown_label_falls_back(clock: FakeClock) -> None:
    class Dumb:
        async def classify(self, text: str, labels: Sequence[str]) -> str | None:
            return "nonsense"

    route = await _router(classifier=Dumb()).route(message("hmm", clock))
    assert route is not None and route.reason == "default"


async def test_domain_events_route_by_type(make_engine: EngineFactory, clock: FakeClock) -> None:
    engine = make_engine()
    assert [w.name for w in engine.router.for_event_type("order.completed")] == [
        "testpack.followup"
    ]
    result = await engine.handle_event(Event(type="nobody.listens", channel="system"))
    assert result.workflow is None
    assert engine.db.audit.list_all(action_prefix="event.unrouted")
