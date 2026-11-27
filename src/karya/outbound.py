"""The single choke point for every outbound message.

Nothing in karya calls :meth:`Connector.send` directly; it goes through
:class:`OutboundGateway.send`, which applies, in order:

1. **Opt-out** - nothing is sent to an opted-out contact except the opt-out
   confirmation itself (``consent_reply=True``).
2. **Quiet hours** - proactive messages during quiet hours are queued in the outbox and
   delivered by the scheduler when quiet hours end.
3. **Rate limit** - at most ``max_outbound_per_contact_per_hour`` messages per contact.

*Proactive* means the business starts the conversation (reminders, feedback requests).
Replies to a message the customer just sent are *reactive*: they skip quiet hours.

``proactive="auto"`` is for anything that may go out long after the customer wrote: a
reply released by an owner approval, a resumed run, a manual dashboard reply. It counts
as reactive only when the contact sent an inbound message within
``compliance.reactive_window_minutes`` (default 60), see
:meth:`OutboundGateway.is_reactive`; otherwise it is proactive and quiet hours apply.

``message_type`` (optional) says what kind of message this is, e.g.
``appointment_reminder`` or ``marketing``. It travels in ``OutboundMessage.metadata`` so a
channel can act on it: the WhatsApp connector picks the approved template configured for
that type (``connectors.whatsapp.templates.<type>``) when it has to send outside the 24-hour
service window, falling back to ``default``. See :data:`MESSAGE_TYPES`.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel

from karya.clock import Clock
from karya.compliance import in_quiet_hours, next_allowed_send_time
from karya.connectors.base import ConnectorRegistry, OutboundMessage
from karya.events import Contact
from karya.models import ContactRecord
from karya.profile import BusinessProfile, ComplianceSettings
from karya.storage import Database

__all__ = ["MESSAGE_TYPES", "OutboundGateway", "SendOutcome", "check_message_type"]

log = logging.getLogger("karya.outbound")

MESSAGE_TYPES: dict[str, str] = {
    "appointment_reminder": "reminder of a booked appointment, visit or reservation",
    "fee_reminder": "fee or instalment due (education)",
    "payment_reminder": "unpaid invoice or bill",
    "deadline_reminder": "upcoming compliance or filing deadline",
    "order_update": "status of an order the customer placed",
    "delivery_update": "delivery attempt, failure or reschedule",
    "back_in_stock": "an item the customer asked about is available again",
    "feedback_request": "asking for feedback or a review after a visit",
    "review_reply": "reply to a review the customer left",
    "announcement": "operational notice (holiday, schedule change)",
    "staff_update": "message to staff (riders, teachers)",
    "owner_alert": "notification to the business owner",
    "marketing": "promotional or re-engagement message",
}
"""Message types the built-in packs use, with what they mean. Packs may use other
``[a-z0-9_]`` names; a connector without a matching template uses its ``default``."""

_MESSAGE_TYPE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def check_message_type(value: str | None) -> str | None:
    """Validate a message type name (``None`` passes)."""
    if value is not None and not _MESSAGE_TYPE.match(value):
        raise ValueError(f"invalid message_type {value!r}: use [a-z0-9_], max 40 characters")
    return value


class SendOutcome(BaseModel):
    status: Literal["sent", "deferred", "blocked", "failed"]
    reason: str | None = None
    channel: str
    message_id: int | None = None
    outbox_id: int | None = None

    @property
    def delivered(self) -> bool:
        return self.status == "sent"


class OutboundGateway:
    def __init__(
        self,
        *,
        db: Database,
        connectors: ConnectorRegistry,
        profile: BusinessProfile,
        compliance: ComplianceSettings,
        clock: Clock,
    ) -> None:
        self.db = db
        self.connectors = connectors
        self.profile = profile
        self.compliance = compliance
        self.clock = clock

    async def send(
        self,
        contact: Contact,
        text: str,
        *,
        channel: str,
        proactive: bool | Literal["auto"],
        thread_id: str | None = None,
        run_id: int | None = None,
        workflow: str | None = None,
        subject: str | None = None,
        message_type: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        consent_reply: bool = False,
    ) -> SendOutcome:
        """Send ``text`` to ``contact`` subject to the rules above.

        ``message_type`` and ``metadata`` are passed to the connector in
        ``OutboundMessage.metadata`` (template selection, template parameters).
        ``consent_reply`` marks the engine's opt-out/opt-in confirmation, the only message
        an opted-out contact can receive.
        """
        check_message_type(message_type)
        record = self.db.contacts.upsert(contact)
        thread = thread_id or f"{channel}:{contact.key}"
        now = self.clock.now()

        if record.opted_out and not consent_reply:
            return self._blocked(record, channel, "opted_out", workflow)
        if proactive == "auto":
            proactive = not self.is_reactive(record)

        if proactive and in_quiet_hours(now, self.profile, self.compliance):
            when = next_allowed_send_time(now, self.profile, self.compliance)
            item = self.db.outbox.enqueue(
                record.id,
                channel,
                text,
                when,
                reason="quiet_hours",
                workflow=workflow,
                message_type=message_type,
            )
            self.db.audit.record(
                "system",
                "message.deferred",
                subject=f"contact:{record.id}",
                channel=channel,
                until=when.isoformat(),
                workflow=workflow,
            )
            return SendOutcome(
                status="deferred", reason="quiet_hours", channel=channel, outbox_id=item.id
            )

        return await self._deliver(
            record,
            contact,
            text,
            channel=channel,
            thread=thread,
            run_id=run_id,
            workflow=workflow,
            subject=subject,
            proactive=proactive,
            metadata=_metadata(message_type, metadata),
        )

    def is_reactive(self, record: ContactRecord) -> bool:
        """True when ``record`` is not opted out and wrote to us within the reactive window
        (``compliance.reactive_window_minutes``). Decides ``proactive="auto"``."""
        if record.opted_out:
            return False
        last = self.db.messages.last_inbound_at(record.id)
        window = timedelta(minutes=self.compliance.reactive_window_minutes)
        return last is not None and self.clock.now() - last <= window

    async def flush_outbox(self) -> list[SendOutcome]:
        """Deliver queued proactive messages whose ``not_before`` has passed."""
        outcomes: list[SendOutcome] = []
        now = self.clock.now()
        for item in self.db.outbox.due(now):
            record = self.db.contacts.get(item.contact_id)
            if record is None or record.opted_out:
                self.db.outbox.mark(item.id, "blocked", "opted_out")
                outcomes.append(
                    SendOutcome(
                        status="blocked",
                        reason="opted_out",
                        channel=item.channel,
                        outbox_id=item.id,
                    )
                )
                continue
            if in_quiet_hours(now, self.profile, self.compliance):
                continue  # clock jumped into another quiet window; try again later
            outcome = await self._deliver(
                record,
                record.to_contact(),
                item.text,
                channel=item.channel,
                thread=f"{item.channel}:{record.key}",
                run_id=None,
                workflow=item.workflow,
                subject=None,
                proactive=True,
                metadata=_metadata(item.message_type, None),
            )
            self.db.outbox.mark(item.id, "sent" if outcome.delivered else "blocked", outcome.reason)
            outcomes.append(outcome.model_copy(update={"outbox_id": item.id}))
        return outcomes

    async def notify_owner(self, text: str) -> SendOutcome | None:
        """Best-effort notification to the business owner (not subject to customer rules)."""
        owner = self.profile.owner
        channel = self.profile.owner_channel
        if not (owner.phone or owner.email) or not self.connectors.has(channel):
            return None
        receipt = await self.connectors.get(channel).send(
            owner, OutboundMessage(text=text, metadata={"message_type": "owner_alert"})
        )
        self.db.audit.record("system", "owner.notified", channel=channel, ok=receipt.ok)
        return SendOutcome(
            status="sent" if receipt.ok else "failed", channel=channel, reason=receipt.error
        )

    async def _deliver(
        self,
        record: ContactRecord,
        contact: Contact,
        text: str,
        *,
        channel: str,
        thread: str,
        run_id: int | None,
        workflow: str | None,
        subject: str | None,
        proactive: bool,
        metadata: dict[str, Any] | None = None,
    ) -> SendOutcome:
        window_start = self.clock.now() - timedelta(hours=1)
        sent_recently = self.db.messages.count_outbound_since(record.id, window_start)
        if sent_recently >= self.compliance.max_outbound_per_contact_per_hour:
            return self._blocked(record, channel, "rate_limited", workflow)

        connector = self.connectors.get(channel)
        receipt = await connector.send(
            contact,
            OutboundMessage(
                text=text, subject=subject, thread_id=thread, metadata=dict(metadata or {})
            ),
        )
        self.db.threads.touch(thread, record.id, channel)
        message = self.db.messages.add(
            thread,
            record.id,
            "out",
            channel,
            text,
            run_id=run_id,
            status="sent" if receipt.ok else "failed",
        )
        self.db.audit.record(
            "system",
            "message.sent" if receipt.ok else "message.failed",
            subject=f"contact:{record.id}",
            channel=channel,
            proactive=proactive,
            workflow=workflow,
            chars=len(text),
            error=receipt.error,
            message_type=(metadata or {}).get("message_type"),
        )
        if not receipt.ok:
            log.warning("send failed on %s: %s", channel, receipt.error)
            return SendOutcome(
                status="failed", reason=receipt.error, channel=channel, message_id=message.id
            )
        return SendOutcome(status="sent", channel=channel, message_id=message.id)

    def _blocked(
        self, record: ContactRecord, channel: str, reason: str, workflow: str | None
    ) -> SendOutcome:
        self.db.audit.record(
            "system",
            "message.blocked",
            subject=f"contact:{record.id}",
            channel=channel,
            reason=reason,
            workflow=workflow,
        )
        log.info("blocked message to contact %s: %s", record.id, reason)
        return SendOutcome(status="blocked", reason=reason, channel=channel)


def _metadata(message_type: str | None, extra: Mapping[str, Any] | None) -> dict[str, Any]:
    data = dict(extra or {})
    if message_type is not None:
        data["message_type"] = message_type
    return data
