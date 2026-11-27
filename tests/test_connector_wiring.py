"""``connectors:`` in karya.yaml selects real connectors; fakes stay the default."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from karya.bootstrap import build_engine, build_registry
from karya.clock import FakeClock
from karya.connectors.email_imap import ImapSmtpConnector
from karya.connectors.fakes import FakeEmailConnector, FakeWhatsAppConnector
from karya.connectors.whatsapp import WhatsAppCloudConnector, WhatsAppConfigError
from karya.llm.scripted import ScriptedProvider
from karya.profile import BusinessProfile, ConnectorsConfig, KaryaConfig, load_config
from karya.storage import Database

WHATSAPP_ENV = {
    "WHATSAPP_PHONE_NUMBER_ID": "123",
    "WHATSAPP_ACCESS_TOKEN": "tok",
    "WHATSAPP_APP_SECRET": "sec",
    "WHATSAPP_VERIFY_TOKEN": "ver",
}
EMAIL_ENV = {
    "KARYA_EMAIL_IMAP_HOST": "imap.example",
    "KARYA_EMAIL_SMTP_HOST": "smtp.example",
    "KARYA_EMAIL_USERNAME": "desk@example.com",
    "KARYA_EMAIL_PASSWORD": "pw",
}


def config(connectors: dict[str, Any] | None = None) -> KaryaConfig:
    data: dict[str, Any] = {"pack": "clinic", "business": {"name": "Test Clinic"}}
    if connectors is not None:
        data["connectors"] = connectors
    return KaryaConfig.model_validate(data)


def test_defaults_are_fakes(clock: FakeClock, db: Database) -> None:
    cfg = config()
    assert cfg.connectors == ConnectorsConfig()
    registry = build_registry(cfg.connectors, clock=clock, db=db, profile=cfg.business)
    assert isinstance(registry.get("whatsapp"), FakeWhatsAppConnector)
    assert isinstance(registry.get("email"), FakeEmailConnector)
    assert registry.has("simulator")
    assert not registry.has_store("sheets") and not registry.has_store("calendar")


def test_existing_clinic_yaml_still_loads() -> None:
    from karya.pack import get_pack

    cfg = load_config(get_pack("clinic").profile_template)
    assert cfg.connectors.whatsapp.provider == "fake"


def test_unknown_provider_is_rejected() -> None:
    with pytest.raises(ValidationError, match="cloud_api"):
        config({"whatsapp": "twilio"})


def test_real_connectors_selected_from_yaml(
    clock: FakeClock, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in {**WHATSAPP_ENV, **EMAIL_ENV}.items():
        monkeypatch.setenv(key, value)
    cfg = config(
        {
            "whatsapp": {
                "provider": "cloud_api",
                "api_version": "v25.0",
                "templates": {"default": {"name": "karya_update", "body_params": ["{text}"]}},
            },
            "email": {"provider": "imap_smtp", "poll_seconds": 120},
        }
    )
    registry = build_registry(cfg.connectors, clock=clock, db=db, profile=cfg.business)
    whatsapp = registry.get("whatsapp")
    email = registry.get("email")
    assert isinstance(whatsapp, WhatsAppCloudConnector)
    assert whatsapp.settings.api_version == "v25.0"
    assert whatsapp.settings.templates["default"].name == "karya_update"
    assert whatsapp.db is db
    assert isinstance(email, ImapSmtpConnector)
    assert email.settings.poll_seconds == 120
    assert email.settings.from_name == "Test Clinic"


def test_missing_secrets_fail_loudly(
    clock: FakeClock, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in WHATSAPP_ENV:
        monkeypatch.delenv(key, raising=False)
    cfg = config({"whatsapp": "cloud_api"})
    with pytest.raises(WhatsAppConfigError, match="WHATSAPP_ACCESS_TOKEN"):
        build_registry(cfg.connectors, clock=clock, db=db, profile=BusinessProfile(name="x"))


def test_google_stores_registered_before_pack_setup(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("googleapiclient")
    from karya.connectors import google

    built: list[tuple[str, str]] = []

    def fake_build(api: str, version: str, *, credentials: Any = None, http: Any = None) -> Any:
        built.append((api, version))
        return object()

    monkeypatch.setattr(google, "build_service", fake_build)
    monkeypatch.setattr(google.GoogleSettings, "credentials", lambda self: "creds")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "sa.json"))
    cfg = config(
        {
            "sheets": {"provider": "google", "spreadsheet_id": "SHEET"},
            "calendar": {"provider": "google", "calendar_id": "cal@group.calendar.google.com"},
        }
    )
    engine = build_engine(
        cfg,
        base_dir=tmp_path,
        provider=ScriptedProvider(),
        clock=clock,
        db=Database(":memory:", clock=clock),
    )
    assert built == [("sheets", "v4"), ("calendar", "v3")]
    sheets = engine.connectors.store("sheets")
    calendar = engine.connectors.store("calendar")
    assert isinstance(sheets, google.GoogleSheetsStore) and sheets.spreadsheet_id == "SHEET"
    assert isinstance(calendar, google.GoogleCalendarStore)
    assert calendar.tz.key == "Asia/Kolkata"
