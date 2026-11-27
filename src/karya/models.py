"""Persisted record types returned by :mod:`karya.storage` repositories."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from karya.events import Contact

__all__ = [
    "Approval",
    "ApprovalStatus",
    "AuditEntry",
    "ContactRecord",
    "Direction",
    "MessageRecord",
    "OutboxItem",
    "Risk",
    "RunRecord",
    "RunStatus",
    "RunStep",
]

Risk = Literal["read", "write", "send", "money"]
"""How dangerous a tool is. ``send`` and ``money`` require owner approval by default."""

Direction = Literal["in", "out"]
RunStatus = Literal[
    "running", "completed", "refused", "max_steps", "truncated", "failed", "skipped"
]
ApprovalStatus = Literal["pending", "executed", "rejected", "failed"]


class ContactRecord(BaseModel):
    id: int
    key: str
    name: str | None
    phone: str | None
    email: str | None
    created_at: datetime
    opted_out: bool = False

    def to_contact(self) -> Contact:
        return Contact(phone=self.phone, email=self.email, name=self.name)


class MessageRecord(BaseModel):
    id: int
    thread_id: str
    contact_id: int | None
    direction: Direction
    channel: str
    text: str
    created_at: datetime
    run_id: int | None = None
    status: str = "sent"


class RunStep(BaseModel):
    """One entry in a run's trace: an LLM call, a tool call, an approval, a reply..."""

    run_id: int
    idx: int
    kind: str
    name: str | None
    payload: dict[str, Any]
    created_at: datetime


class RunRecord(BaseModel):
    id: int
    workflow: str
    thread_id: str | None
    contact_id: int | None
    event_id: str | None
    status: RunStatus
    model: str | None
    stop_reason: str | None
    steps: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    started_at: datetime
    finished_at: datetime | None
    error: str | None
    transcript: list[dict[str, Any]] = Field(default_factory=list)


class Approval(BaseModel):
    """A proposed tool call waiting for (or decided by) the owner."""

    id: int
    status: ApprovalStatus
    workflow: str
    tool: str
    risk: Risk
    proposed_input: dict[str, Any]
    final_input: dict[str, Any] | None
    summary: str
    run_id: int | None
    tool_call_id: str | None
    contact_id: int | None
    thread_id: str | None
    created_at: datetime
    decided_at: datetime | None
    decided_by: str | None
    note: str | None
    result: Any = None

    @property
    def edited(self) -> bool:
        return self.final_input is not None and self.final_input != self.proposed_input


class AuditEntry(BaseModel):
    id: int
    ts: datetime
    actor: str
    action: str
    subject: str | None
    details: dict[str, Any]


class OutboxItem(BaseModel):
    """A proactive message deferred by quiet hours."""

    id: int
    contact_id: int
    channel: str
    text: str
    not_before: datetime
    status: Literal["queued", "sent", "blocked"]
    reason: str | None
    created_at: datetime
    workflow: str | None
    message_type: str | None = None
