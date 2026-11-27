"""Claude via the official ``anthropic`` SDK (Messages API, manual tool-use loop).

Notes on the request shape (anthropic SDK 2.x):

* The beta Messages endpoint is used so that server-side refusal fallbacks
  (``fallbacks="default"`` with the ``server-side-fallback-2026-07-01`` beta) can be
  enabled. On models without fallback support the request runs on the requested model
  alone, so this is safe to leave on.
* Assistant turns are echoed back exactly as returned (``provider_raw``), which keeps
  thinking blocks and fallback markers intact across tool-use iterations.
* Thinking is left at the model default (adaptive); ``effort`` is sent through
  ``output_config``.
* Top-level ``cache_control`` enables automatic prompt caching of the stable prefix
  (tools + system prompt). The volatile parts (current time, customer message) live in
  the last user turn, after the cached prefix.
"""

from __future__ import annotations

from typing import Any, cast

from karya.llm.base import (
    ChatMessage,
    LLMRequest,
    LLMResponse,
    StopReason,
    TextBlock,
    ToolCall,
    ToolResultBlock,
    Usage,
)

__all__ = ["AnthropicProvider"]

FALLBACK_BETA = "server-side-fallback-2026-07-01"

_STOP_REASONS: dict[str, StopReason] = {
    "end_turn": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "stop_sequence": "stop_sequence",
    "refusal": "refusal",
    "pause_turn": "pause_turn",
    "model_context_window_exceeded": "max_tokens",
}


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        effort: str | None = "medium",
        server_side_fallback: bool = True,
        prompt_caching: bool = True,
        client: Any = None,
    ) -> None:
        if client is None:
            from anthropic import AsyncAnthropic

            client = AsyncAnthropic(api_key=api_key) if api_key else AsyncAnthropic()
        self._client = client
        self.effort = effort
        self.server_side_fallback = server_side_fallback
        self.prompt_caching = prompt_caching

    def build_params(self, request: LLMRequest) -> dict[str, Any]:
        """Translate a neutral request into ``beta.messages.create`` keyword arguments."""
        params: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": [_to_param(m) for m in request.messages],
        }
        if request.tools:
            params["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in request.tools
            ]
            params["tool_choice"] = {"type": "auto"}
        if self.effort:
            params["output_config"] = {"effort": self.effort}
        if self.prompt_caching:
            params["cache_control"] = {"type": "ephemeral"}
        if self.server_side_fallback:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    async def complete(self, request: LLMRequest) -> LLMResponse:
        params = self.build_params(request)
        response = await self._client.beta.messages.create(**params)
        return self.parse_response(response)

    @staticmethod
    def parse_response(response: Any) -> LLMResponse:
        content: list[TextBlock | ToolCall] = []
        raw: list[dict[str, Any]] = []
        for block in response.content:
            raw.append(cast("dict[str, Any]", block.model_dump(mode="json", exclude_none=True)))
            if block.type == "text":
                content.append(TextBlock(text=block.text))
            elif block.type == "tool_use":
                content.append(ToolCall(id=block.id, name=block.name, input=dict(block.input)))
        usage = response.usage
        details = getattr(response, "stop_details", None)
        return LLMResponse(
            content=content,
            stop_reason=_STOP_REASONS.get(str(response.stop_reason), "other"),
            usage=Usage(
                input_tokens=usage.input_tokens or 0,
                output_tokens=usage.output_tokens or 0,
                cache_read_input_tokens=usage.cache_read_input_tokens or 0,
                cache_creation_input_tokens=usage.cache_creation_input_tokens or 0,
            ),
            model=str(response.model),
            provider_raw=raw,
            refusal_category=getattr(details, "category", None) if details else None,
        )


def _to_param(message: ChatMessage) -> dict[str, Any]:
    if message.role == "assistant" and message.provider_raw is not None:
        return {"role": "assistant", "content": message.provider_raw}
    blocks: list[dict[str, Any]] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            blocks.append({"type": "text", "text": block.text})
        elif isinstance(block, ToolCall):
            blocks.append(
                {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
            )
        elif isinstance(block, ToolResultBlock):
            blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.tool_call_id,
                    "content": block.content,
                    "is_error": block.is_error,
                }
            )
    return {"role": message.role, "content": blocks}
