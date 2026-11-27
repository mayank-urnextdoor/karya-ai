"""In-memory connectors: the simulator plus recording fakes for WhatsApp and email.

The fakes record every outbound message in :attr:`RecordingConnector.sent` so tests and
demos can assert on exactly what would have been delivered. Real implementations
(WhatsApp Cloud API, IMAP/SMTP) replace them behind the same :class:`Connector` protocol.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from karya.clock import Clock, SystemClock
from karya.connectors.base import EventSink, OutboundMessage, SendReceipt
from karya.events import Attachment, Contact, Event

if TYPE_CHECKING:
    from fastapi import APIRouter

__all__ = [
    "FakeEmailConnector",
    "FakeWhatsAppConnector",
    "RecordingConnector",
    "SentMessage",
    "SimulatorConnector",
]


@dataclass(frozen=True)
class SentMessage:
    contact: Contact
    message: OutboundMessage
    sent_at: datetime
    provider_message_id: str


class RecordingConnector:
    """Base for in-memory connectors: remembers the sink and records sends."""

    name = "recording"

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        on_send: Callable[[SentMessage], None] | None = None,
    ) -> None:
        self.clock = clock or SystemClock()
        self.sent: list[SentMessage] = []
        self.on_send = on_send
        self._sink: EventSink | None = None
        self._ids = itertools.count(1)
        self.started = False

    async def start(self, sink: EventSink) -> None:
        self._sink = sink
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def send(self, contact: Contact, message: OutboundMessage) -> SendReceipt:
        provider_id = f"{self.name}-{next(self._ids)}"
        record = SentMessage(contact, message, self.clock.now(), provider_id)
        self.sent.append(record)
        if self.on_send is not None:
            self.on_send(record)
        return SendReceipt(ok=True, channel=self.name, provider_message_id=provider_id)

    def webhook_router(self) -> APIRouter | None:
        return None

    async def receive(
        self,
        contact: Contact,
        text: str,
        *,
        attachments: list[Attachment] | None = None,
        raw: dict[str, object] | None = None,
    ) -> object:
        """Simulate an inbound message from ``contact`` and push it to the engine."""
        if self._sink is None:
            raise RuntimeError(f"{self.name} connector has not been started")
        event = Event(
            channel=self.name,
            contact=contact,
            text=text,
            attachments=attachments or [],
            raw=dict(raw or {}),
            received_at=self.clock.now(),
        )
        return await self._sink(event)

    def texts_to(self, contact: Contact) -> list[str]:
        return [s.message.text for s in self.sent if s.contact.key == contact.key]


class SimulatorConnector(RecordingConnector):
    """Chat with the engine as a customer (used by ``karya simulate`` and tests)."""

    name = "simulator"


class FakeWhatsAppConnector(RecordingConnector):
    """Stands in for the WhatsApp Cloud API connector."""

    name = "whatsapp"


class FakeEmailConnector(RecordingConnector):
    """Stands in for an IMAP/SMTP connector. Uses ``OutboundMessage.subject``."""

    name = "email"
