"""Human-in-the-loop approvals and the tool execution gate.

Every tool call - from the LLM agent *or* from a deterministic workflow handler - goes
through :meth:`ToolGate.call`, which:

1. rejects tools that are not on the workflow's allowlist;
2. validates the input against the tool's pydantic model;
3. asks the workflow's :class:`ApprovalPolicy` whether the call needs the owner (any
   non-``read`` call also does when ``ToolContext.sender_verified`` is false); if so,
   stores an :class:`~karya.models.Approval` (``pending``) and returns
   ``status="pending_approval"`` *without executing anything*;
4. otherwise executes the tool and audits the call.

The owner later approves (optionally with edited input) or rejects the approval; see
:meth:`karya.engine.Engine.approve` / :meth:`~karya.engine.Engine.reject`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from karya.models import Risk
from karya.tools import AnyTool, ToolContext, ToolError, to_jsonable

__all__ = ["ApprovalPolicy", "ToolGate", "ToolOutcome"]

log = logging.getLogger("karya.approvals")


class ApprovalPolicy(BaseModel):
    """Which tool calls need the owner's approval in a workflow.

    By default every ``send`` and ``money`` tool needs approval. ``auto_approve`` lists
    tool names the owner has pre-approved for this workflow (e.g. day-before reminders);
    ``always_require`` forces approval even for low-risk tools. ``money`` tools can never
    be auto-approved.
    """

    model_config = ConfigDict(frozen=True)

    require_for: frozenset[Risk] = Field(default=frozenset({"send", "money"}))
    auto_approve: frozenset[str] = frozenset()
    always_require: frozenset[str] = frozenset()

    @model_validator(mode="after")
    def _no_overlap(self) -> ApprovalPolicy:
        both = self.auto_approve & self.always_require
        if both:
            raise ValueError(f"tools both auto-approved and always-required: {sorted(both)}")
        return self

    @classmethod
    def default(cls) -> ApprovalPolicy:
        return cls()

    @classmethod
    def auto(cls, *tool_names: str) -> ApprovalPolicy:
        """Default policy, but with ``tool_names`` pre-approved by the owner."""
        return cls(auto_approve=frozenset(tool_names))

    def merged(
        self, *, auto_approve: Iterable[str] = (), always_require: Iterable[str] = ()
    ) -> ApprovalPolicy:
        """Apply per-deployment overrides from ``karya.yaml``."""
        always = self.always_require | frozenset(always_require)
        auto = (self.auto_approve | frozenset(auto_approve)) - always
        return ApprovalPolicy(
            require_for=self.require_for, auto_approve=auto, always_require=always
        )

    def requires_approval(self, tool: AnyTool) -> bool:
        if tool.name in self.always_require or tool.risk == "money":
            return True
        if tool.name in self.auto_approve:
            return False
        return tool.risk in self.require_for

    def check_tools(self, tools: Iterable[AnyTool]) -> None:
        """Raise if this policy tries to auto-approve a ``money`` tool."""
        for tool in tools:
            if tool.risk == "money" and tool.name in self.auto_approve:
                raise ValueError(f"money tool {tool.name!r} cannot be auto-approved")


class ToolOutcome(BaseModel):
    """What happened when a tool was called. ``model_text()`` is what the LLM sees."""

    status: Literal["ok", "error", "pending_approval", "not_allowed"]
    tool: str
    output: Any = None
    error: str | None = None
    approval_id: int | None = None

    def model_text(self) -> str:
        import json

        if self.status == "ok":
            return json.dumps(self.output, ensure_ascii=False, default=str)
        if self.status == "pending_approval":
            return (
                f"PENDING_OWNER_APPROVAL (approval #{self.approval_id}). Nothing has been "
                "sent or done yet. Tell the customer the team will confirm shortly; do not "
                "claim it is done."
            )
        return f"ERROR: {self.error}"

    @property
    def is_error(self) -> bool:
        return self.status in ("error", "not_allowed")


class ToolGate:
    """Applies the allowlist and approval policy, then runs tools."""

    def __init__(self, tools: dict[str, AnyTool]) -> None:
        self.tools = tools

    async def call(
        self,
        ctx: ToolContext,
        name: str,
        raw_input: dict[str, Any],
        *,
        allowed: Iterable[str],
        policy: ApprovalPolicy,
        tool_call_id: str | None = None,
    ) -> ToolOutcome:
        tool = self.tools.get(name)
        if tool is None or name not in set(allowed):
            ctx.db.audit.record(
                "agent",
                "tool.not_allowed",
                subject=f"tool:{name}",
                workflow=ctx.workflow,
                run_id=ctx.run_id,
            )
            return ToolOutcome(
                status="not_allowed",
                tool=name,
                error=f"tool {name!r} is not available in this workflow",
            )
        try:
            args = tool.parse(raw_input)
        except ValidationError as exc:
            return ToolOutcome(status="error", tool=name, error=_short_validation(exc))

        # A sender the channel could not authenticate (e.g. spoofed email From:) may not
        # change or send anything on its own, whatever the workflow pre-approved.
        unverified = not ctx.sender_verified and tool.risk != "read"
        if policy.requires_approval(tool) or unverified:
            contact_id = ctx.db.contacts.upsert(ctx.contact).id if ctx.contact else None
            summary = tool.describe_call(args)
            if unverified:
                summary = f"[sender not verified] {summary}"
            approval = ctx.db.approvals.create(
                workflow=ctx.workflow,
                tool=name,
                risk=tool.risk,
                proposed_input=args.model_dump(mode="json"),
                summary=summary,
                run_id=ctx.run_id,
                tool_call_id=tool_call_id,
                contact_id=contact_id,
                thread_id=ctx.thread_id,
            )
            ctx.db.audit.record(
                "agent",
                "approval.requested",
                subject=f"approval:{approval.id}",
                tool=name,
                risk=tool.risk,
                workflow=ctx.workflow,
                unverified_sender=unverified,
            )
            return ToolOutcome(status="pending_approval", tool=name, approval_id=approval.id)

        return await self.execute(ctx, tool, args, actor="agent")

    async def execute(
        self, ctx: ToolContext, tool: AnyTool, args: BaseModel, *, actor: str
    ) -> ToolOutcome:
        """Run a tool unconditionally (policy already satisfied) and audit it."""
        try:
            output = to_jsonable(await tool(ctx, args))
        except ToolError as exc:
            return ToolOutcome(status="error", tool=tool.name, error=str(exc))
        except Exception as exc:
            log.exception("tool %s crashed", tool.name)
            ctx.db.audit.record(
                actor,
                "tool.crashed",
                subject=f"tool:{tool.name}",
                error=type(exc).__name__,
                workflow=ctx.workflow,
            )
            return ToolOutcome(
                status="error", tool=tool.name, error=f"internal error in {tool.name}"
            )
        if tool.risk != "read":
            ctx.db.audit.record(
                actor,
                "tool.executed",
                subject=f"tool:{tool.name}",
                risk=tool.risk,
                workflow=ctx.workflow,
                run_id=ctx.run_id,
            )
        return ToolOutcome(status="ok", tool=tool.name, output=output)


def _short_validation(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(p) for p in err["loc"]) or "input"
        parts.append(f"{loc}: {err['msg']}")
    return "invalid input - " + "; ".join(parts)
