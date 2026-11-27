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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING

from karya.tools import AnyTool
from karya.workflows import Workflow

if TYPE_CHECKING:
    from karya.connectors.base import ConnectorRegistry

__all__ = ["Pack", "PackSetup", "discover_packs", "get_pack"]

log = logging.getLogger("karya.packs")

PackSetup = Callable[["ConnectorRegistry", Path], Awaitable[None]]
"""Seeds stores for a pack: ``await setup(registry, data_dir)``."""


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
