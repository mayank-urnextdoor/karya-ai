"""Cross-pack keyword routing: specificity scoring, deterministic ties, order independence."""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.base import LLMProvider, LLMRequest, LLMResponse
from karya.llm.scripted import ScriptedProvider
from karya.pack import discover_packs, get_pack
from karya.profile import BusinessProfile, load_config
from karya.storage import Database
from karya.workflows import Router, Workflow, keyword_specificity, on_message

ALL_PACKS = (
    "ca_firm",
    "clinic",
    "coaching",
    "logistics",
    "real_estate",
    "restaurant",
    "retail",
    "salon",
)
START = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
_PACKS = discover_packs()
ASHA = Contact(phone="+919000000999", name="Asha")

# Realistic messages with one clearly right answer when every built-in pack is loaded.
EXPECTED = [
    ("Where is my parcel? AWB SL10001", "logistics.tracking"),
    ("mera parcel kab aayega", "logistics.tracking"),
    ("my parcel arrived damaged", "logistics.tracking"),
    ("I want to reschedule the delivery, please redeliver tomorrow", "logistics.reschedule"),
    ("book a table for 4 tonight", "restaurant.reservations"),
    ("cancel my table booking", "restaurant.reservations"),
    ("menu please", "restaurant.orders"),
    ("haircut appointment tomorrow", "salon.booking"),
    ("cancel my haircut", "salon.booking"),
    ("beard trim price", "salon.booking"),
    ("is the 2BHK flat in Baner available for rent", "real_estate.enquiry"),
    ("can I see the flat on Sunday, site visit", "real_estate.site_visits"),
    ("cancel my site visit", "real_estate.site_visits"),
    ("which documents are pending for my ITR", "ca_firm.documents"),
    ("has my ITR been filed", "ca_firm.queries"),
    ("what are the fees for JEE batch", "coaching.admission"),
    ("I have a doubt in physics numerical", "coaching.doubts"),
    ("order status ORD-1042", "retail.orders"),
    ("is atta in stock", "retail.orders"),
    ("I want a refund, the product was damaged", "retail.returns"),
    ("I need to book a doctor appointment, milna hai", "clinic.booking"),
    ("is there parking near the clinic? what is the UPI id", "clinic.faq"),
]


def _workflows(names: Sequence[str] = ALL_PACKS) -> list[Workflow]:
    packs = _PACKS
    return [replace(w, name=packs[n].qualified(w)) for n in names for w in packs[n].workflows]


def _msg(text: str) -> Event:
    return Event(channel="whatsapp", contact=ASHA, text=text, thread_id=None)


class Picks:
    """A tie-breaker that answers a fixed label and records what it was asked."""

    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.asked: list[list[str]] = []

    async def classify(self, text: str, labels: Sequence[str]) -> str | None:
        self.asked.append(list(labels))
        return self.answer


# ----------------------------------------------------------------------------- scoring
def test_keyword_specificity() -> None:
    assert keyword_specificity("where") == pytest.approx(0.1)
    assert keyword_specificity("where is") == pytest.approx(0.1)  # stop-words only
    assert keyword_specificity("fees") == 1
    assert keyword_specificity("kitni fees") == 1.5
    assert keyword_specificity("site visit") == 2
    assert keyword_specificity("site visit") > keyword_specificity("visit")


@pytest.mark.parametrize(("text", "workflow"), EXPECTED)
async def test_all_eight_packs_route_realistic_messages(text: str, workflow: str) -> None:
    route = await Router(_workflows()).route(_msg(text))
    assert route is not None
    assert route.workflow.name == workflow, route


async def test_where_is_my_order_is_not_the_clinic_faq() -> None:
    route = await Router(_workflows()).route(_msg("where is my order"))
    assert route is not None and route.workflow.name in {"restaurant.orders", "retail.orders"}


async def test_rare_keyword_beats_common_one() -> None:
    wfs = [
        Workflow("a.common", "x", on_message(keywords=["status"])),
        Workflow("b.common", "x", on_message(keywords=["status"])),
        Workflow("c.rare", "x", on_message(keywords=["awb"])),
    ]
    route = await Router(wfs).route(_msg("status of awb 123"))
    assert route is not None and route.workflow.name == "c.rare"


async def test_stop_word_keyword_only_decides_when_nothing_else_matches() -> None:
    wfs = [
        Workflow("a.faq", "x", on_message(keywords=["where", "kahan"])),
        Workflow("b.orders", "x", on_message(keywords=["order"])),
    ]
    router = Router(wfs)
    best = await router.route(_msg("where is my order"))
    assert best is not None and best.workflow.name == "b.orders"
    only = await router.route(_msg("kahan ho aap"))
    assert only is not None and (only.workflow.name, only.reason) == ("a.faq", "keyword")


# -------------------------------------------------------------------------- tie-breaks
async def test_routing_is_independent_of_pack_order() -> None:
    texts = [t for t, _ in EXPECTED] + ["where is my order", "kya hai", "namaste", "status"]
    reference = Router(_workflows())
    rng = random.Random(7)
    orders = [list(reversed(ALL_PACKS))]
    for _ in range(4):
        shuffled = list(ALL_PACKS)
        rng.shuffle(shuffled)
        orders.append(shuffled)
    for order in orders:
        router = Router(_workflows(order))
        for text in texts:
            expected, got = await reference.route(_msg(text)), await router.route(_msg(text))
            assert expected is not None and got is not None
            assert got.workflow.name == expected.workflow.name, (order, text)


async def test_llm_tie_breaker_only_called_on_a_real_tie() -> None:
    picks = Picks("retail_orders")
    router = Router(_workflows(), tie_breaker=picks)
    route = await router.route(_msg("where is my order"))
    assert route is not None
    assert (route.workflow.name, route.reason) == ("retail.orders", "keyword+intent")
    assert picks.asked == [["restaurant_orders", "retail_orders"]]
    # a clear winner never costs a model call
    await router.route(_msg("Where is my parcel? AWB SL10001"))
    assert len(picks.asked) == 1


async def test_tie_breaker_unknown_answer_or_error_falls_back() -> None:
    class Broken:
        async def classify(self, text: str, labels: Sequence[str]) -> str | None:
            raise RuntimeError("provider down")

    for breaker in (Picks("nonsense"), Picks(None), Broken()):
        route = await Router(_workflows(), tie_breaker=breaker).route(_msg("where is my order"))
        assert route is not None and route.reason == "keyword"
        assert route.workflow.name == "restaurant.orders"  # deterministic: by name


async def test_primary_pack_wins_remaining_ties_and_default() -> None:
    router = Router(_workflows(), primary_pack="retail")
    tie = await router.route(_msg("where is my order"))
    assert tie is not None and tie.workflow.name == "retail.orders"
    fallback = await router.route(_msg("namaste"))
    assert fallback is not None and (fallback.workflow.name, fallback.reason) == (
        "retail.orders",
        "default",
    )


# ------------------------------------------------------------------------------ engine
def _engine(names: Sequence[str], business_type: str = "business") -> Engine:
    clock = FakeClock(START)
    return Engine(
        profile=BusinessProfile(name="Multi", type=business_type),
        packs=[get_pack(n) for n in names],
        db=Database(":memory:", clock=clock),
        provider=ScriptedProvider(),
        connectors=default_registry(clock),
        clock=clock,
    )


def test_engine_pack_order_is_irrelevant() -> None:
    forward, backward = _engine(ALL_PACKS), _engine(list(reversed(ALL_PACKS)))
    assert [p.name for p in forward.packs] == [p.name for p in backward.packs]
    assert list(forward.workflows) == list(backward.workflows)
    assert forward.primary_pack is None


def test_engine_primary_pack_from_business_type() -> None:
    assert _engine(ALL_PACKS, "retail").primary_pack == "retail"
    assert _engine(["salon"]).primary_pack == "salon"  # the only pack


async def test_engine_routes_where_is_my_order_to_its_own_business() -> None:
    engine = _engine(ALL_PACKS, "retail")
    route = await engine.router.route(_msg("where is my order"))
    assert route is not None and route.workflow.name == "retail.orders"


def test_build_engine_adds_llm_tie_breaker_only_for_real_multi_pack() -> None:
    config = load_config(get_pack("clinic").profile_template)
    clock = FakeClock(START)

    class RealProvider:
        """Stands in for a configured model provider (never called here)."""

        name = "real"

        async def complete(self, request: LLMRequest) -> LLMResponse:
            raise AssertionError("not called")

    def build(packs: list[str], provider: LLMProvider) -> Engine:
        config.packs = packs
        return build_engine(
            config,
            base_dir=get_pack("clinic").root,
            provider=provider,
            clock=clock,
            db=Database(":memory:", clock=clock),
            connectors=default_registry(clock),
        )

    assert build(["clinic", "salon"], RealProvider()).router.tie_breaker is not None
    assert build(["clinic"], RealProvider()).router.tie_breaker is None  # one business
    assert build(["clinic", "salon"], ScriptedProvider()).router.tie_breaker is None  # offline
