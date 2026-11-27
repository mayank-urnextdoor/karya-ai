"""Connector contract and registry.

A *connector* is a channel the business talks through (WhatsApp, email, the terminal
simulator). It does two things:

* **inbound** - turns provider payloads (webhooks, IMAP polls, terminal input) into
  :class:`~karya.events.Event` objects and hands them to the ``EventSink`` it was given
  in :meth:`Connector.start`;
* **outbound** - delivers a text to a contact with :meth:`Connector.send`.

Connectors never decide *whether* to send: opt-outs, quiet hours and rate limits are
enforced by :class:`karya.outbound.OutboundGateway` before ``send`` is called.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from karya.connectors.stores import CalendarStore, SheetsStore
from karya.events import Contact, Event

if TYPE_CHECKING:
    from fastapi import APIRouter

__all__ = [
    "Connector",
    "ConnectorRegistry",
    "EventSink",
    "OutboundMessage",
    "SendReceipt",
]

EventSink = Callable[[Event], Awaitable[Any]]
"""Callback a connector uses to push inbound events into the engine."""


class OutboundMessage(BaseModel):
    text: str
    subject: str | None = Field(default=None, description="Used by email; ignored elsewhere.")
    thread_id: str | None = None
    template: str | None = Field(
        default=None,
        description="Provider template name (e.g. a WhatsApp approved template) if required.",
    )
    metadata: dict[str, Any] = Field(default_factory=dict)


class SendReceipt(BaseModel):
    ok: bool
    channel: str
    provider_message_id: str | None = None
    error: str | None = None


@runtime_checkable
class Connector(Protocol):
    """A messaging channel. ``name`` must equal the ``Event.channel`` it produces."""

    name: str

    async def start(self, sink: EventSink) -> None:
        """Begin receiving (start polling, remember the sink for webhooks, ...)."""
        ...

    async def stop(self) -> None: ...

    async def send(self, contact: Contact, message: OutboundMessage) -> SendReceipt: ...

    def webhook_router(self) -> APIRouter | None:
        """Optional FastAPI router mounted at ``/webhooks/<name>`` by ``karya run``."""
        ...


class ConnectorRegistry:
    """Holds the connectors and data stores (sheets, calendar, ...) for one engine."""

    def __init__(self) -> None:
        self._connectors: dict[str, Connector] = {}
        self._stores: dict[str, object] = {}

    # connectors -----------------------------------------------------------------
    def register(self, connector: Connector) -> None:
        if connector.name in self._connectors:
            raise ValueError(f"connector {connector.name!r} already registered")
        self._connectors[connector.name] = connector

    def get(self, name: str) -> Connector:
        try:
            return self._connectors[name]
        except KeyError:
            raise KeyError(
                f"no connector named {name!r}; registered: {sorted(self._connectors)}"
            ) from None

    def has(self, name: str) -> bool:
        return name in self._connectors

    def connectors(self) -> list[Connector]:
        return list(self._connectors.values())

    # stores ---------------------------------------------------------------------
    def register_store(self, name: str, store: object) -> None:
        self._stores[name] = store

    def has_store(self, name: str) -> bool:
        return name in self._stores

    def store(self, name: str) -> object:
        try:
            return self._stores[name]
        except KeyError:
            raise KeyError(f"no store named {name!r}; registered: {sorted(self._stores)}") from None

    @property
    def sheets(self) -> SheetsStore:
        value = self.store("sheets")
        if not isinstance(value, SheetsStore):
            raise TypeError(f"store 'sheets' is {type(value).__name__}, not a SheetsStore")
        return value

    @property
    def calendar(self) -> CalendarStore:
        value = self.store("calendar")
        if not isinstance(value, CalendarStore):
            raise TypeError(f"store 'calendar' is {type(value).__name__}, not a CalendarStore")
        return value
