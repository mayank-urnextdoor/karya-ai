"""Tools every pack can put on a workflow allowlist."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from karya.events import Contact
from karya.outbound import check_message_type
from karya.tools import ToolContext, ToolError, tool

__all__ = [
    "BUILTIN_TOOLS",
    "EscalateInput",
    "SendMessageInput",
    "escalate_to_owner",
    "send_message",
]


class SendMessageInput(BaseModel):
    phone: str | None = Field(default=None, description="Recipient phone in E.164, e.g. +9198...")
    email: str | None = None
    name: str | None = None
    text: str = Field(min_length=1, max_length=2000)
    channel: str | None = Field(default=None, description="Defaults to the current channel")
    message_type: str | None = Field(
        default=None,
        description="Kind of message, e.g. appointment_reminder, fee_reminder, order_update, "
        "marketing. Lets the channel pick the matching approved template.",
    )

    @field_validator("message_type")
    @classmethod
    def _valid_type(cls, value: str | None) -> str | None:
        return check_message_type(value)

    @model_validator(mode="after")
    def _has_recipient(self) -> SendMessageInput:
        if not (self.phone or self.email):
            raise ValueError("phone or email is required")
        return self


@tool(
    risk="send",
    summary=lambda a: f"Send to {a.name or a.phone or a.email}: {a.text}",
)
async def send_message(ctx: ToolContext, args: SendMessageInput) -> dict[str, object]:
    """Send a proactive message to a customer. Subject to opt-out, quiet hours and rate limits."""
    channel = args.channel or ctx.channel or ctx.profile.owner_channel
    outcome = await ctx.outbound.send(
        Contact(phone=args.phone, email=args.email, name=args.name),
        args.text,
        channel=channel,
        proactive=True,
        run_id=ctx.run_id,
        workflow=ctx.workflow,
        message_type=args.message_type,
    )
    if outcome.status in ("blocked", "failed"):
        raise ToolError(f"message not sent ({outcome.status}: {outcome.reason})")
    return {"status": outcome.status, "reason": outcome.reason}


class EscalateInput(BaseModel):
    category: Literal["medical", "complaint", "billing", "other"] = Field(
        description="Why a human is needed"
    )
    summary: str = Field(max_length=500, description="One or two lines for the owner")
    draft_reply: str = Field(
        max_length=1000,
        description="Suggested reply to the customer; the owner can edit it before sending",
    )


@tool(
    risk="send",
    summary=lambda a: f"[{a.category}] {a.summary} | draft reply: {a.draft_reply}",
)
async def escalate_to_owner(ctx: ToolContext, args: EscalateInput) -> dict[str, object]:
    """Hand the conversation to the owner. Use for anything you must not answer yourself
    (medical questions, complaints, refunds). The owner reviews and may edit your draft
    reply; it is only sent to the customer after the owner approves."""
    contact = ctx.require_contact()
    if ctx.channel is None:
        raise ToolError("no channel to reply on")
    outcome = await ctx.outbound.send(
        contact,
        args.draft_reply,
        channel=ctx.channel,
        proactive="auto",  # runs when the owner approves, possibly hours later
        thread_id=ctx.thread_id,
        run_id=ctx.run_id,
        workflow=ctx.workflow,
    )
    if outcome.status in ("blocked", "failed"):
        raise ToolError(f"reply not sent ({outcome.status}: {outcome.reason})")
    return {"status": outcome.status, "reason": outcome.reason}


BUILTIN_TOOLS = (send_message, escalate_to_owner)
