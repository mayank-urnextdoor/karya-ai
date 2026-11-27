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
from karya.profile import BusinessProfile, ConnectorsConfig, KaryaConfig, LLMSettings
from karya.storage import Database
from karya.workflows import IntentClassifier, LLMIntentClassifier

__all__ = [
    "MissingAPIKeyError",
    "build_engine",
    "build_registry",
    "default_registry",
    "make_provider",
]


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


def build_registry(
    settings: ConnectorsConfig,
    *,
    clock: Clock,
    db: Database,
    profile: BusinessProfile,
    on_send: Callable[[SentMessage], None] | None = None,
) -> ConnectorRegistry:
    """Registry from the ``connectors:`` section of ``karya.yaml``.

    Unconfigured channels keep their fakes and unconfigured stores are left for the
    pack's ``setup`` hook (in-memory). Real implementations read secrets from the
    environment and are imported lazily so their optional dependencies stay optional.
    """
    registry = ConnectorRegistry()
    registry.register(SimulatorConnector(clock=clock, on_send=on_send))
    if settings.whatsapp.provider == "cloud_api":
        from karya.connectors.whatsapp import WhatsAppCloudConnector, WhatsAppSettings

        registry.register(
            WhatsAppCloudConnector(
                WhatsAppSettings.from_env(**settings.whatsapp.options), db=db, clock=clock
            )
        )
    else:
        registry.register(FakeWhatsAppConnector(clock=clock, on_send=on_send))
    if settings.email.provider == "imap_smtp":
        from karya.connectors.email_imap import EmailSettings, ImapSmtpConnector

        options = {"from_name": profile.name, **settings.email.options}
        registry.register(ImapSmtpConnector(EmailSettings.from_env(**options), db=db, clock=clock))
    else:
        registry.register(FakeEmailConnector(clock=clock, on_send=on_send))
    if settings.sheets.provider == "google":
        from karya.connectors.google import GoogleSettings, GoogleSheetsStore

        google = GoogleSettings.from_env(**settings.sheets.options)
        registry.register_store("sheets", GoogleSheetsStore.from_settings(google))
    if settings.calendar.provider == "google":
        from karya.connectors.google import GoogleCalendarStore, GoogleSettings

        google = GoogleSettings.from_env(**settings.calendar.options)
        registry.register_store(
            "calendar", GoogleCalendarStore.from_settings(google, timezone=profile.timezone)
        )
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
    provider = provider or make_provider(config.llm)
    tie_breaker: IntentClassifier | None = None
    if len(packs) > 1 and not isinstance(provider, ScriptedProvider):
        # Several packs in one engine: let the model settle genuinely ambiguous keyword
        # ties (one short classification call, only on a tie).
        tie_breaker = LLMIntentClassifier(provider, config.llm.model)
    return Engine(
        profile=config.business,
        packs=packs,
        db=db,
        provider=provider,
        connectors=connectors
        or build_registry(config.connectors, clock=clock, db=db, profile=config.business),
        clock=clock,
        compliance=config.compliance,
        llm=config.llm,
        workflow_overrides=config.workflows,
        classifier=classifier,
        tie_breaker=tie_breaker,
        data_dir=data_dir,
    )
