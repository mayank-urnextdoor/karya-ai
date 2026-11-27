"""Factories that turn a :class:`~karya.profile.KaryaConfig` into a running engine."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from karya.clock import Clock, SystemClock
from karya.connectors.base import ConnectorRegistry
from karya.connectors.fakes import (
    FakeEmailConnector,
    FakeWhatsAppConnector,
    SentMessage,
    SimulatorConnector,
)
from karya.engine import Engine
from karya.llm.anthropic import AnthropicProvider
from karya.llm.base import LLMProvider
from karya.llm.scripted import ScriptedProvider
from karya.pack import get_pack
from karya.profile import KaryaConfig, LLMSettings
from karya.storage import Database
from karya.workflows import IntentClassifier

__all__ = ["MissingAPIKeyError", "build_engine", "default_registry", "make_provider"]


class MissingAPIKeyError(RuntimeError):
    pass


def default_registry(
    clock: Clock, *, on_send: Callable[[SentMessage], None] | None = None
) -> ConnectorRegistry:
    """Simulator + recording WhatsApp/email fakes. Real connectors replace the fakes."""
    registry = ConnectorRegistry()
    registry.register(SimulatorConnector(clock=clock, on_send=on_send))
    registry.register(FakeWhatsAppConnector(clock=clock, on_send=on_send))
    registry.register(FakeEmailConnector(clock=clock, on_send=on_send))
    return registry


def make_provider(settings: LLMSettings) -> LLMProvider:
    if settings.provider == "scripted":
        return ScriptedProvider()
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        raise MissingAPIKeyError(
            "ANTHROPIC_API_KEY is not set. Export it (see .env.example) or use the offline "
            "demo: karya simulate --pack clinic --script english"
        )
    return AnthropicProvider(
        effort=settings.effort, server_side_fallback=settings.server_side_fallback
    )


def build_engine(
    config: KaryaConfig,
    *,
    base_dir: Path,
    provider: LLMProvider | None = None,
    clock: Clock | None = None,
    db: Database | None = None,
    connectors: ConnectorRegistry | None = None,
    classifier: IntentClassifier | None = None,
) -> Engine:
    clock = clock or SystemClock()
    if db is None:
        path = Path(config.storage.path)
        db = Database(path if path.is_absolute() else base_dir / path, clock=clock)
    packs = [get_pack(name) for name in config.packs]
    data_dir = base_dir / "data" if (base_dir / "data").is_dir() else None
    return Engine(
        profile=config.business,
        packs=packs,
        db=db,
        provider=provider or make_provider(config.llm),
        connectors=connectors or default_registry(clock),
        clock=clock,
        compliance=config.compliance,
        llm=config.llm,
        workflow_overrides=config.workflows,
        classifier=classifier,
        data_dir=data_dir,
    )
