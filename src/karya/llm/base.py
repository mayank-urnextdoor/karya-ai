"""Provider-neutral LLM types and the :class:`LLMProvider` protocol.

The agent runtime only speaks these types, so it can run against Claude
(:class:`~karya.llm.anthropic.AnthropicProvider`) or a deterministic script
(:class:`~karya.llm.scripted.ScriptedProvider`) without changes.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

__all__ = [
    "Block",
    "ChatMessage",
    "LLMProvider",
    "LLMRequest",
    "LLMResponse",
    "StopReason",
    "TextBlock",
    "ToolCall",
    "ToolResultBlock",
    "ToolSpec",
    "Usage",
]

StopReason = Literal[
    "end_turn", "tool_use", "max_tokens", "stop_sequence", "refusal", "pause_turn", "other"
]


class TextBlock(BaseModel):
    type: Literal["text"] = "text"
    text: str


class ToolCall(BaseModel):
    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    input: dict[str, Any] = Field(default_factory=dict)


class ToolResultBlock(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    tool_call_id: str
    content: str
    is_error: bool = False


Block = Annotated[TextBlock | ToolCall | ToolResultBlock, Field(discriminator="type")]


class ChatMessage(BaseModel):
    """One conversation turn.

    ``provider_raw`` carries provider-specific assistant content (for Claude: thinking
    blocks with signatures) that must be replayed unchanged on the next request. Other
    providers ignore it.
    """

    role: Literal["user", "assistant"]
    content: list[Block]
    provider_raw: list[dict[str, Any]] | None = None

    @classmethod
    def user_text(cls, text: str) -> ChatMessage:
        return cls(role="user", content=[TextBlock(text=text)])

    def text(self) -> str:
        return "\n".join(b.text for b in self.content if isinstance(b, TextBlock))


class ToolSpec(BaseModel):
    name: str
    description: str
    input_schema: dict[str, Any]


class LLMRequest(BaseModel):
    model: str
    system: str
    messages: list[ChatMessage]
    tools: list[ToolSpec] = Field(default_factory=list)
    max_tokens: int = 4096
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Not sent to the model; for providers/tests."
    )


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


class LLMResponse(BaseModel):
    content: list[TextBlock | ToolCall]
    stop_reason: StopReason
    usage: Usage = Field(default_factory=Usage)
    model: str
    provider_raw: list[dict[str, Any]] | None = None
    refusal_category: str | None = None

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [b for b in self.content if isinstance(b, ToolCall)]

    @property
    def text(self) -> str:
        return "\n".join(b.text for b in self.content if isinstance(b, TextBlock)).strip()

    def as_message(self) -> ChatMessage:
        return ChatMessage(
            role="assistant", content=list(self.content), provider_raw=self.provider_raw
        )


@runtime_checkable
class LLMProvider(Protocol):
    name: str

    async def complete(self, request: LLMRequest) -> LLMResponse: ...
