"""``ensure_sheet_tabs``: every pack's tabs are seeded whatever the pack load order."""

from __future__ import annotations

import itertools
import random
from pathlib import Path

import pytest

from karya.connectors.base import ConnectorRegistry
from karya.connectors.stores import InMemorySheetsStore, Row
from karya.pack import discover_packs, ensure_sheet_tabs

BUILT_IN = (
    "ca_firm",
    "clinic",
    "coaching",
    "logistics",
    "real_estate",
    "restaurant",
    "retail",
    "salon",
)


async def _tabs_after_setup(order: list[str] | tuple[str, ...]) -> dict[str, int]:
    packs = discover_packs()
    registry = ConnectorRegistry()
    for name in order:
        pack = packs[name]
        assert pack.setup is not None
        await pack.setup(registry, pack.data_dir)
    store = registry.store("sheets")
    assert isinstance(store, InMemorySheetsStore)
    return {tab: len(await store.read_rows(tab)) for tab in store._rows}


# No two built-in packs share a tab name (restaurant's is "takeaway_orders", retail's
# "orders"), so every tab has one owner whatever the load order.
SHARED_TABS: set[str] = set()


async def _expected() -> dict[str, int]:
    expected: dict[str, int] = {}
    for name in BUILT_IN:
        alone = await _tabs_after_setup([name])
        clash = (set(alone) & set(expected)) - SHARED_TABS
        assert not clash, f"{name} shares tab names {clash} with another pack"
        expected.update(alone)
    return expected


async def test_every_load_order_seeds_every_tab() -> None:
    expected = await _expected()
    assert expected["appointments"] > 0  # clinic's tab, the one that used to go missing
    orders: list[list[str]] = [list(BUILT_IN), list(reversed(BUILT_IN))]
    rng = random.Random(20261127)
    for _ in range(6):
        shuffled = list(BUILT_IN)
        rng.shuffle(shuffled)
        orders.append(shuffled)
    for order in orders:
        seeded = await _tabs_after_setup(order)
        assert set(seeded) == set(expected), order
        for tab in set(expected) - SHARED_TABS:
            assert seeded[tab] == expected[tab], (order, tab)


async def test_restaurant_and_retail_no_longer_share_a_tab(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tabs = await _tabs_after_setup(["restaurant", "retail"])
    assert "takeaway_orders" in tabs and "orders" in tabs
    assert "already exists without columns" not in caplog.text


def test_tab_name_clash_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    registry = ConnectorRegistry()
    ensure_sheet_tabs(registry, {"orders": ["order_id", "phone"]})
    ensure_sheet_tabs(registry, {"orders": ["order_id", "items"]})
    assert "already exists without columns" in caplog.text


@pytest.mark.parametrize("pair", list(itertools.permutations(["clinic", "salon", "retail"], 2)))
async def test_clinic_tab_seeded_after_any_pack(pair: tuple[str, str]) -> None:
    tabs = await _tabs_after_setup(pair)
    assert ("appointments" in tabs) == ("clinic" in pair)


async def test_setup_is_idempotent_and_keeps_existing_rows() -> None:
    clinic = discover_packs()["clinic"]
    assert clinic.setup is not None
    registry = ConnectorRegistry()
    await clinic.setup(registry, clinic.data_dir)
    sheets = registry.store("sheets")
    assert isinstance(sheets, InMemorySheetsStore)
    before = len(await sheets.read_rows("appointments"))
    await sheets.append_row("appointments", {})
    await clinic.setup(registry, clinic.data_dir)
    assert len(await sheets.read_rows("appointments")) == before + 1


class RealSheets:
    """Stands in for a real (e.g. Google) store: must never be seeded."""

    async def headers(self, sheet: str) -> list[str]:
        return []

    async def read_rows(self, sheet: str) -> list[Row]:
        return []

    async def find_rows(self, sheet: str, **match: str) -> list[Row]:
        return []

    async def append_row(self, sheet: str, values: dict[str, str]) -> Row:
        raise AssertionError("seeding must not write to a real store")

    async def update_row(self, sheet: str, index: int, changes: dict[str, str]) -> Row:
        raise AssertionError("seeding must not write to a real store")


async def test_real_store_is_never_seeded() -> None:
    registry = ConnectorRegistry()
    real = RealSheets()
    registry.register_store("sheets", real)
    packs = discover_packs()
    for name in BUILT_IN:
        setup = packs[name].setup
        assert setup is not None
        await setup(registry, packs[name].data_dir)
    assert registry.store("sheets") is real
    assert ensure_sheet_tabs(registry, {"x": ["a"]}) == []


def test_ensure_sheet_tabs_headers_rows_and_csv(tmp_path: Path) -> None:
    (tmp_path / "from_csv.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    registry = ConnectorRegistry()
    created = ensure_sheet_tabs(
        registry,
        {
            "plain": ["x", "y"],
            "seeded": (["x", "y"], [{"x": "1", "y": "2", "ignored": "z"}]),
            "from_csv": ["ignored"],
        },
        data_dir=tmp_path,
    )
    assert created == ["plain", "seeded", "from_csv"]
    store = registry.store("sheets")
    assert isinstance(store, InMemorySheetsStore)
    assert store._rows["plain"] == []
    assert store._rows["seeded"] == [{"x": "1", "y": "2"}]
    assert store._rows["from_csv"] == [{"a": "1", "b": "2"}]
    assert ensure_sheet_tabs(registry, {"plain": ["x"]}) == []  # already there
