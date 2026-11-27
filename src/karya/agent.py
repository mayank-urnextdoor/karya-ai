"""The agent runtime: a bounded tool-use loop over any :class:`LLMProvider`.

One call to :meth:`AgentRuntime.run` drives the model until it produces a final answer,
refuses, runs out of steps or hits the output limit. Every model call and tool call is
recorded as a run step, and token usage plus estimated cost is accumulated on the run.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from karya.approvals import ApprovalPolicy, ToolGate
from karya.compliance import redact
from karya.llm.base import ChatMessage, LLMProvider, LLMRequest, ToolResultBlock
from karya.llm.pricing import estimate_cost
from karya.models import RunStatus
from karya.prompts import wrap_untrusted
from karya.tools import ToolContext

__all__ = ["FALLBACK_REPLY", "AgentResult", "AgentRuntime"]

log = logging.getLogger("karya.agent")

FALLBACK_REPLY = (
    "Sorry, I can't help with that here. I've passed your message to the team and "
    "someone will get back to you."
)


@dataclass
class AgentResult:
    status: RunStatus
    reply: str | None
    stop_reason: str | None = None
    approval_ids: list[int] = field(default_factory=list)
    messages: list[ChatMessage] = field(default_factory=list)
    needs_owner: bool = False
    """True when the run ended abnormally (refusal, step limit) and a human should look."""


class AgentRuntime:
    def __init__(
        self,
        provider: LLMProvider,
        gate: ToolGate,
        *,
        model: str,
        max_tokens: int = 4096,
        max_steps: int = 8,
    ) -> None:
        self.provider = provider
        self.gate = gate
        self.model = model
        self.max_tokens = max_tokens
        self.max_steps = max_steps

    async def run(
        self,
        ctx: ToolContext,
        *,
        system: str,
        messages: list[ChatMessage],
        allowed_tools: Sequence[str],
        policy: ApprovalPolicy,
        max_steps: int | None = None,
    ) -> AgentResult:
        assert ctx.run_id is not None, "runs must be started before the agent loop"
        run_id = ctx.run_id
        db = ctx.db
        tools = [self.gate.tools[name].spec() for name in allowed_tools if name in self.gate.tools]
        limit = max_steps or self.max_steps
        approvals: list[int] = []

        for _ in range(limit):
            request = LLMRequest(
                model=self.model,
                system=system,
                messages=messages,
                tools=tools,
                max_tokens=self.max_tokens,
            )
            response = await self.provider.complete(request)
            db.runs.add_usage(
                run_id,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                cache_read_tokens=response.usage.cache_read_input_tokens,
                cache_write_tokens=response.usage.cache_creation_input_tokens,
                cost_usd=estimate_cost(response.model, response.usage),
            )
            db.runs.add_step(
                run_id,
                "llm",
                response.model,
                {
                    "stop_reason": response.stop_reason,
                    "tool_calls": [c.name for c in response.tool_calls],
                    "text": redact(response.text)[:500],
                    "usage": response.usage.model_dump(),
                },
            )
            messages.append(response.as_message())

            if response.stop_reason == "refusal":
                db.runs.add_step(run_id, "refusal", None, {"category": response.refusal_category})
                return AgentResult(
                    "refused", FALLBACK_REPLY, "refusal", approvals, messages, needs_owner=True
                )

            if response.stop_reason == "pause_turn":
                continue

            if response.tool_calls:
                results: list[ToolResultBlock] = []
                for call in response.tool_calls:
                    outcome = await self.gate.call(
                        ctx,
                        call.name,
                        call.input,
                        allowed=allowed_tools,
                        policy=policy,
                        tool_call_id=call.id,
                    )
                    if outcome.approval_id is not None:
                        approvals.append(outcome.approval_id)
                    db.runs.add_step(
                        run_id,
                        "tool",
                        call.name,
                        {
                            "input": call.input,
                            "status": outcome.status,
                            "output": outcome.output,
                            "error": outcome.error,
                            "approval_id": outcome.approval_id,
                        },
                    )
                    text = outcome.model_text()
                    if outcome.status == "ok":
                        text = wrap_untrusted(text, source=call.name, tag="tool_output")
                    results.append(
                        ToolResultBlock(
                            tool_call_id=call.id, content=text, is_error=outcome.is_error
                        )
                    )
                messages.append(ChatMessage(role="user", content=list(results)))
                continue

            if response.stop_reason == "max_tokens":
                return AgentResult(
                    "truncated",
                    response.text or FALLBACK_REPLY,
                    "max_tokens",
                    approvals,
                    messages,
                    needs_owner=not response.text,
                )
            return AgentResult(
                "completed", response.text or None, response.stop_reason, approvals, messages
            )

        log.warning("run %s hit the step limit (%s)", run_id, limit)
        return AgentResult(
            "max_steps", FALLBACK_REPLY, "max_steps", approvals, messages, needs_owner=True
        )
