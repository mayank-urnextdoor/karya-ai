"""Packs: a business vertical bundled as persona + tools + workflows + samples.

Packs are discovered from two places:

* modules inside the built-in :mod:`karya.packs` package that define ``PACK``;
* installed distributions exposing an entry point in the ``karya.packs`` group, e.g.
  ``[project.entry-points."karya.packs"] bakery = "karya_bakery:PACK"``.

See ``PACK_AUTHORING.md`` for the full guide.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING

from karya.connectors.stores import InMemoryCalendarStore, InMemorySheetsStore
from karya.tools import AnyTool
from karya.workflows import Workflow

if TYPE_CHECKING:
    from karya.connectors.base import ConnectorRegistry

__all__ = [
    "Pack",
    "PackSetup",
    "TabSeed",
    "discover_packs",
    "ensure_calendar_store",
    "ensure_sheet_tabs",
    "get_pack",
]

log = logging.getLogger("karya.packs")

PackSetup = Callable[["ConnectorRegistry", Path], Awaitable[None]]
"""Seeds stores for a pack: ``await setup(registry, data_dir)``."""


TabSeed = Sequence[str] | tuple[Sequence[str], Iterable[Mapping[str, str]]]
"""Seed for one sheet tab: its headers, or ``(headers, rows)``."""


def ensure_sheet_tabs(
    registry: ConnectorRegistry,
    tabs: Mapping[str, TabSeed],
    *,
    data_dir: Path | None = None,
) -> list[str]:
    """Make sure every tab a pack needs exists in the in-memory sheets store.

    Call this from a pack's ``setup`` hook. It is safe whatever the load order of packs:

    * no ``sheets`` store yet -> an :class:`InMemorySheetsStore` is registered;
    * an in-memory store already registered (by another pack) -> only the *missing*
      tabs are added; existing tabs and their rows are left untouched (idempotent);
    * a real store (e.g. Google Sheets) -> nothing is seeded: those tabs belong to the
      owner, never to sample data.

    A tab is seeded from ``data_dir/<tab>.csv`` when that file exists, otherwise from the
    given headers (and rows). Returns the names of the tabs that were created.
    """
    if not registry.has_store("sheets"):
        registry.register_store("sheets", InMemorySheetsStore())
    store = registry.store("sheets")
    if not isinstance(store, InMemorySheetsStore):
        return []
    created: list[str] = []
    for tab, seed in tabs.items():
        if store.has_sheet(tab):
            wanted = _split_seed(seed)[0]
            missing = [h for h in wanted if h not in store.header_names(tab)]
            if missing:
                # Two packs use the same tab name with different columns. Only possible
                # when several packs share one in-memory store (testing); a deployment
                # runs one business and gives each pack its own spreadsheet.
                log.warning(
                    "sheet tab %r already exists without columns %s; another loaded pack "
                    "uses the same tab name",
                    tab,
                    missing,
                )
            continue
        csv_path = data_dir / f"{tab}.csv" if data_dir is not None else None
        if csv_path is not None and csv_path.exists():
            store.load_csv(tab, csv_path)
        else:
            headers, rows = _split_seed(seed)
            store.create_sheet(tab, headers)
            store.add_rows(tab, rows)
        created.append(tab)
    return created


def _split_seed(seed: TabSeed) -> tuple[list[str], list[Mapping[str, str]]]:
    if isinstance(seed, tuple) and len(seed) == 2 and not isinstance(seed[0], str):
        headers, rows = seed
        return [str(h) for h in headers], list(rows)  # type: ignore[arg-type]
    return [str(h) for h in seed], []


def ensure_calendar_store(registry: ConnectorRegistry) -> None:
    """Register an :class:`InMemoryCalendarStore` unless a calendar store exists."""
    if not registry.has_store("calendar"):
        registry.register_store("calendar", InMemoryCalendarStore())


@dataclass(frozen=True)
class Pack:
    name: str
    """Short identifier, ``[a-z0-9_]``; prefixes workflow names (``clinic.booking``)."""
    title: str
    description: str
    persona: str
    """First section of the system prompt for this pack's LLM workflows."""
    tools: tuple[AnyTool, ...]
    workflows: tuple[Workflow, ...]
    root: Path
    """Directory holding ``karya.yaml``, ``data/`` and ``demos/``."""
    setup: PackSetup | None = None
    required_stores: tuple[str, ...] = ()
    """Stores the pack's tools need, e.g. ``("calendar", "sheets")``."""
    languages: tuple[str, ...] = ("en",)
    tags: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.name.replace("_", "").isalnum() or not self.name.islower():
            raise ValueError(f"pack name must be lowercase [a-z0-9_]: {self.name!r}")
        names = [t.name for t in self.tools]
        if len(names) != len(set(names)):
            raise ValueError(f"pack {self.name!r} has duplicate tool names")

    @property
    def profile_template(self) -> Path:
        return self.root / "karya.yaml"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def demos_dir(self) -> Path:
        return self.root / "demos"

    def demo_scripts(self) -> dict[str, Path]:
        if not self.demos_dir.is_dir():
            return {}
        return {p.stem: p for p in sorted(self.demos_dir.glob("*.yaml"))}

    def qualified(self, workflow: Workflow) -> str:
        return workflow.name if "." in workflow.name else f"{self.name}.{workflow.name}"


def _builtin_packs() -> dict[str, Pack]:
    import karya.packs as builtin

    found: dict[str, Pack] = {}
    for info in pkgutil.iter_modules(builtin.__path__):
        module = importlib.import_module(f"karya.packs.{info.name}")
        pack = getattr(module, "PACK", None)
        if isinstance(pack, Pack):
            found[pack.name] = pack
    return found


def discover_packs() -> dict[str, Pack]:
    """All available packs by name. Entry-point packs override built-ins of the same name."""
    packs = _builtin_packs()
    for ep in entry_points(group="karya.packs"):
        try:
            pack = ep.load()
        except Exception:
            log.exception("failed to load pack entry point %s", ep.name)
            continue
        if isinstance(pack, Pack):
            packs[pack.name] = pack
        else:
            log.warning("entry point %s did not resolve to a karya Pack", ep.name)
    return packs


def get_pack(name: str) -> Pack:
    packs = discover_packs()
    try:
        return packs[name]
    except KeyError:
        raise KeyError(f"unknown pack {name!r}; available: {sorted(packs)}") from None
