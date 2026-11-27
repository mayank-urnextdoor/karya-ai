"""The single choke point for every outbound message.

Nothing in karya calls :meth:`Connector.send` directly; it goes through
:class:`OutboundGateway.send`, which applies, in order:

1. **Opt-out** - proactive messages to opted-out contacts are blocked.
2. **Rate limit** - at most ``max_outbound_per_contact_per_hour`` messages per contact.
3. **Quiet hours** - proactive messages during quiet hours are queued in the outbox and
   delivered by the scheduler when quiet hours end.

*Proactive* means the business starts the conversation (reminders, feedback requests).
Replies to a message the customer just sent are *reactive*: they skip quiet hours and
are allowed for opted-out contacts, because the customer asked a question.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel

from karya.clock import Clock
from karya.compliance import in_quiet_hours, next_allowed_send_time
from karya.connectors.base import ConnectorRegistry, OutboundMessage
from karya.events import Contact
from karya.models import ContactRecord
from karya.profile import BusinessProfile, ComplianceSettings
from karya.storage import Database

__all__ = ["OutboundGateway", "SendOutcome"]

log = logging.getLogger("karya.outbound")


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
        proactive: bool,
        thread_id: str | None = None,
        run_id: int | None = None,
        workflow: str | None = None,
        subject: str | None = None,
    ) -> SendOutcome:
        record = self.db.contacts.upsert(contact)
        thread = thread_id or f"{channel}:{contact.key}"
        now = self.clock.now()

        if proactive and record.opted_out:
            return self._blocked(record, channel, "opted_out", workflow)

        if proactive and in_quiet_hours(now, self.profile, self.compliance):
            when = next_allowed_send_time(now, self.profile, self.compliance)
            item = self.db.outbox.enqueue(
                record.id, channel, text, when, reason="quiet_hours", workflow=workflow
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
        )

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
        receipt = await self.connectors.get(channel).send(owner, OutboundMessage(text=text))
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
    ) -> SendOutcome:
        window_start = self.clock.now() - timedelta(hours=1)
        sent_recently = self.db.messages.count_outbound_since(record.id, window_start)
        if sent_recently >= self.compliance.max_outbound_per_contact_per_hour:
            return self._blocked(record, channel, "rate_limited", workflow)

        connector = self.connectors.get(channel)
        receipt = await connector.send(
            contact, OutboundMessage(text=text, subject=subject, thread_id=thread)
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
