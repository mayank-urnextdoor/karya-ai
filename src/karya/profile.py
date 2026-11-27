"""Business profile and ``karya.yaml`` configuration.

A ``karya.yaml`` file has this shape (every section except ``business`` is optional)::

    pack: clinic                  # which pack(s) to load; a string or a list
    business:                     # -> BusinessProfile
      name: Sharma Family Clinic
      type: clinic
      timezone: Asia/Kolkata
      languages: [en, hinglish]
      hours: {mon: ["10:00-13:00", "17:00-20:00"], sun: []}
      services: {...}             # free-form: menu, catalog, fees, doctors
      policies: {...}             # free-form: cancellation, payment, privacy
      owner: {name: Dr. Sharma, phone: "+91..."}
    compliance: {quiet_hours: {start: "21:00", end: "09:00"}}
    llm: {provider: anthropic, model: claude-sonnet-5-5}
    storage: {path: karya.db}
    connectors:                   # optional; fakes/in-memory stores are the default
      whatsapp: {provider: cloud_api, templates: {default: {name: karya_update}}}
      email: {provider: imap_smtp}
      sheets: {provider: google, spreadsheet_id: "..."}
      calendar: {provider: google, calendar_id: "...@group.calendar.google.com"}
    workflows:                    # per-workflow approval overrides
      clinic.feedback: {auto_approve: [send_message]}
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from karya.events import Contact

__all__ = [
    "WEEKDAYS",
    "BusinessProfile",
    "ComplianceSettings",
    "ConnectorChoice",
    "ConnectorsConfig",
    "KaryaConfig",
    "LLMSettings",
    "Language",
    "QuietHours",
    "StorageSettings",
    "TimeWindow",
    "WorkflowOverride",
    "load_config",
    "load_profile",
]

Language = Literal["en", "hi", "hinglish"]
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _parse_hhmm(value: str) -> time:
    hours, minutes = value.strip().split(":")
    return time(int(hours), int(minutes))


class TimeWindow(BaseModel):
    """A local-time window inside one day, e.g. 10:00-13:00."""

    model_config = ConfigDict(frozen=True)

    start: time
    end: time

    @classmethod
    def parse(cls, value: str) -> TimeWindow:
        start, end = value.split("-")
        window = cls(start=_parse_hhmm(start), end=_parse_hhmm(end))
        if window.end <= window.start:
            raise ValueError(f"time window must end after it starts: {value!r}")
        return window

    def __str__(self) -> str:
        return f"{self.start:%H:%M}-{self.end:%H:%M}"


class QuietHours(BaseModel):
    """No proactive messages between ``start`` and ``end`` (local time; may wrap midnight)."""

    start: time = time(21, 0)
    end: time = time(9, 0)

    @field_validator("start", "end", mode="before")
    @classmethod
    def _parse(cls, value: Any) -> Any:
        return _parse_hhmm(value) if isinstance(value, str) else value

    def contains(self, local: time) -> bool:
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end


class ComplianceSettings(BaseModel):
    """Global safety rails applied by the engine regardless of workflow."""

    opt_out_keywords: list[str] = Field(
        default_factory=lambda: ["stop", "unsubscribe", "band karo", "bandh karo", "mat bhejo"]
    )
    opt_in_keywords: list[str] = Field(default_factory=lambda: ["start", "subscribe", "shuru karo"])
    quiet_hours: QuietHours = Field(default_factory=QuietHours)
    max_outbound_per_contact_per_hour: int = 10
    max_inbound_chars: int = Field(default=4000, ge=100)
    """Longer inbound messages are cut to this length before they are stored or shown
    to the model."""
    max_inbound_runs_per_contact_per_hour: int = Field(default=20, ge=1)
    """Above this many runs for one contact in an hour, further messages get one holding
    reply and an owner alert instead of a model run."""
    reactive_window_minutes: int = Field(default=60, ge=0)
    """A delayed reply (``proactive="auto"``: approvals, resumed runs, dashboard replies)
    counts as reactive only if the contact wrote within this many minutes."""
    redact_pii_in_logs: bool = True


class BusinessProfile(BaseModel):
    """Everything the agent is allowed to know about the business.

    ``services`` and ``policies`` are deliberately free-form: a clinic stores fees and
    doctors, a bakery stores a menu. Packs document the keys they read.
    """

    name: str
    type: str = "business"
    description: str = ""
    timezone: str = "Asia/Kolkata"
    languages: list[Language] = Field(default_factory=lambda: list[Language](["en"]))
    hours: dict[str, list[str]] = Field(default_factory=dict)
    address: str = ""
    maps_url: str | None = None
    phone: str | None = None
    services: dict[str, Any] = Field(default_factory=dict)
    policies: dict[str, Any] = Field(default_factory=dict)
    owner: Contact = Field(default_factory=Contact)
    owner_channel: str = "whatsapp"

    @field_validator("timezone")
    @classmethod
    def _valid_tz(cls, value: str) -> str:
        ZoneInfo(value)  # raises if unknown
        return value

    @field_validator("hours")
    @classmethod
    def _valid_hours(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        cleaned: dict[str, list[str]] = {}
        for day, windows in value.items():
            key = day.strip().lower()[:3]
            if key not in WEEKDAYS:
                raise ValueError(f"unknown weekday {day!r}; use mon..sun")
            for window in windows:
                TimeWindow.parse(window)
            cleaned[key] = list(windows)
        return cleaned

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def local(self, moment: datetime) -> datetime:
        """Convert an aware datetime into the business timezone."""
        return moment.astimezone(self.tz)

    def windows_on(self, day: date) -> list[TimeWindow]:
        """Opening windows for a local calendar date (empty when closed)."""
        return [TimeWindow.parse(w) for w in self.hours.get(WEEKDAYS[day.weekday()], [])]

    def is_open(self, moment: datetime) -> bool:
        local = self.local(moment)
        return any(w.start <= local.time() < w.end for w in self.windows_on(local.date()))

    def next_local_time(self, after: datetime, at: time) -> datetime:
        """Next aware datetime (business tz) strictly after ``after`` whose clock reads ``at``."""
        local = self.local(after)
        candidate = datetime.combine(local.date(), at, tzinfo=self.tz)
        if candidate <= local:
            candidate = datetime.combine(local.date() + timedelta(days=1), at, tzinfo=self.tz)
        return candidate

    def hours_summary(self) -> str:
        lines = []
        for day in WEEKDAYS:
            windows = self.hours.get(day)
            lines.append(f"{day}: {', '.join(windows) if windows else 'closed'}")
        return "; ".join(lines)


class LLMSettings(BaseModel):
    provider: Literal["anthropic", "scripted"] = "anthropic"
    model: str = "claude-sonnet-5-5"
    max_tokens: int = 4096
    max_steps: int = 8
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = "medium"
    server_side_fallback: bool = True


class StorageSettings(BaseModel):
    path: str = "karya.db"


class ConnectorChoice(BaseModel):
    """Which implementation backs a channel or store, plus its non-secret options.

    Extra keys (e.g. ``templates``, ``spreadsheet_id``) are passed to the implementation's
    settings; secrets always come from environment variables.
    """

    model_config = ConfigDict(extra="allow")

    provider: str

    @property
    def options(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class ConnectorsConfig(BaseModel):
    """``connectors:`` section. Defaults keep the offline fakes."""

    whatsapp: ConnectorChoice = Field(default_factory=lambda: ConnectorChoice(provider="fake"))
    email: ConnectorChoice = Field(default_factory=lambda: ConnectorChoice(provider="fake"))
    sheets: ConnectorChoice = Field(default_factory=lambda: ConnectorChoice(provider="memory"))
    calendar: ConnectorChoice = Field(default_factory=lambda: ConnectorChoice(provider="memory"))

    @field_validator("whatsapp", "email", "sheets", "calendar", mode="before")
    @classmethod
    def _shorthand(cls, value: Any) -> Any:
        return {"provider": value} if isinstance(value, str) else value

    @model_validator(mode="after")
    def _known_providers(self) -> ConnectorsConfig:
        allowed = {
            "whatsapp": {"fake", "cloud_api"},
            "email": {"fake", "imap_smtp"},
            "sheets": {"memory", "google"},
            "calendar": {"memory", "google"},
        }
        for name, providers in allowed.items():
            chosen = getattr(self, name).provider
            if chosen not in providers:
                raise ValueError(
                    f"connectors.{name}.provider must be one of {sorted(providers)}, not {chosen!r}"
                )
        return self


class WorkflowOverride(BaseModel):
    """Per-workflow approval overrides from ``karya.yaml``."""

    auto_approve: list[str] = Field(default_factory=list)
    always_require: list[str] = Field(default_factory=list)
    enabled: bool = True


class KaryaConfig(BaseModel):
    """The parsed ``karya.yaml``."""

    packs: list[str] = Field(default_factory=list, alias="pack")
    business: BusinessProfile
    compliance: ComplianceSettings = Field(default_factory=ComplianceSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    connectors: ConnectorsConfig = Field(default_factory=ConnectorsConfig)
    workflows: dict[str, WorkflowOverride] = Field(default_factory=dict)

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("packs", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        return [value] if isinstance(value, str) else value


def load_config(path: str | Path) -> KaryaConfig:
    """Load and validate a ``karya.yaml`` file."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping at the top level")
    return KaryaConfig.model_validate(data)


def load_profile(path: str | Path) -> BusinessProfile:
    """Load only the ``business`` section of a ``karya.yaml`` file."""
    return load_config(path).business
