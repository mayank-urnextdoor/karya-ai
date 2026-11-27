"""The :class:`Event` model: the single shape every channel pushes into the engine."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from karya.clock import utcnow

__all__ = ["Attachment", "Contact", "Event", "new_id"]


def new_id(prefix: str = "evt") -> str:
    """Return a short, sortable-enough unique id such as ``evt_3f9a1c2b7d4e``."""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Contact(BaseModel):
    """A person the business talks to. At least one of phone/email should be set.

    Phones are stored in E.164 form (``+919812345678``) when the channel provides it.
    """

    model_config = ConfigDict(frozen=True)

    phone: str | None = None
    email: str | None = None
    name: str | None = None

    @property
    def key(self) -> str:
        """Stable identity used for storage lookups (phone wins over email)."""
        if self.phone:
            return f"phone:{self.phone}"
        if self.email:
            return f"email:{self.email.lower()}"
        return f"name:{self.name or 'anonymous'}"

    @property
    def display(self) -> str:
        return self.name or self.phone or self.email or "unknown"


class Attachment(BaseModel):
    """A file or media item attached to an inbound message."""

    model_config = ConfigDict(frozen=True)

    kind: str = Field(description="image | audio | video | document | location | other")
    url: str | None = None
    mime_type: str | None = None
    filename: str | None = None
    caption: str | None = None


class Event(BaseModel):
    """Something happened that the business may need to act on.

    ``type`` is ``"message"`` for customer messages. Schedules use ``"schedule"`` and
    packs/connectors may emit domain events such as ``"appointment.completed"``; those
    are matched by :func:`karya.workflows.on_event`.

    ``text`` is *untrusted customer data*. The agent runtime never places it in the
    system prompt and always wraps it before showing it to the model.
    """

    id: str = Field(default_factory=new_id)
    type: str = "message"
    channel: str = Field(
        description="whatsapp | email | sheet | calendar | schedule | simulator | system | ..."
    )
    contact: Contact | None = None
    text: str = ""
    attachments: list[Attachment] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)
    received_at: datetime = Field(default_factory=utcnow)
    thread_id: str | None = None
    sender_verified: bool = True
    """False when the channel could not authenticate the sender (e.g. email that failed
    DMARC/DKIM). Non-read tool calls in such a run always need the owner's approval."""

    @model_validator(mode="after")
    def _default_thread(self) -> Event:
        if self.thread_id is None and self.contact is not None:
            self.thread_id = f"{self.channel}:{self.contact.key}"
        return self
