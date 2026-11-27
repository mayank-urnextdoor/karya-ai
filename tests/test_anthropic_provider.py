"""AnthropicProvider request/response translation, offline (no network, no API key)."""

from __future__ import annotations

from typing import Any

from anthropic.types.beta import BetaMessage

from karya.llm.anthropic import FALLBACK_BETA, AnthropicProvider
from karya.llm.base import (
    ChatMessage,
    LLMRequest,
    TextBlock,
    ToolCall,
    ToolResultBlock,
    ToolSpec,
)


class FakeMessages:
    def __init__(self, response: BetaMessage) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def create(self, **params: Any) -> BetaMessage:
        self.calls.append(params)
        return self.response


class FakeClient:
    def __init__(self, response: BetaMessage) -> None:
        self.beta = type("Beta", (), {})()
        self.beta.messages = FakeMessages(response)


def _message(**overrides: Any) -> BetaMessage:
    data: dict[str, Any] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": "Checking slots."},
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "find_free_slots",
                "input": {"day": "2026-12-08"},
            },
        ],
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 120,
            "output_tokens": 30,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": None,
        },
    }
    data.update(overrides)
    return BetaMessage.model_validate(data)


REQUEST = LLMRequest(
    model="claude-sonnet-5-5",
    system="sys",
    messages=[
        ChatMessage.user_text("hi"),
        ChatMessage(
            role="assistant",
            content=[ToolCall(id="t1", name="x", input={})],
            provider_raw=[
                {"type": "thinking", "thinking": "", "signature": "s"},
                {"type": "tool_use", "id": "t1", "name": "x", "input": {}},
            ],
        ),
        ChatMessage(
            role="user",
            content=[ToolResultBlock(tool_call_id="t1", content="ok"), TextBlock(text="more")],
        ),
    ],
    tools=[ToolSpec(name="x", description="d", input_schema={"type": "object"})],
    max_tokens=1000,
)


def test_build_params() -> None:
    provider = AnthropicProvider(client=FakeClient(_message()), effort="low")
    params = provider.build_params(REQUEST)
    assert params["model"] == "claude-sonnet-5-5"
    assert params["system"] == "sys"
    assert params["tool_choice"] == {"type": "auto"}
    assert params["output_config"] == {"effort": "low"}
    assert params["betas"] == [FALLBACK_BETA] and params["fallbacks"] == "default"
    assert params["cache_control"] == {"type": "ephemeral"}
    messages = params["messages"]
    # assistant turns are replayed verbatim (thinking blocks + signatures preserved)
    assert messages[1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "s"}
    assert messages[2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "t1",
        "content": "ok",
        "is_error": False,
    }
    assert messages[2]["content"][1] == {"type": "text", "text": "more"}


def test_build_params_can_disable_extras() -> None:
    provider = AnthropicProvider(
        client=FakeClient(_message()), effort=None, server_side_fallback=False, prompt_caching=False
    )
    params = provider.build_params(REQUEST.model_copy(update={"tools": []}))
    for key in ("betas", "fallbacks", "output_config", "cache_control", "tools", "tool_choice"):
        assert key not in params


async def test_complete_parses_response() -> None:
    client = FakeClient(_message())
    response = await AnthropicProvider(client=client).complete(REQUEST)
    assert response.stop_reason == "tool_use"
    assert response.text == "Checking slots."
    assert response.tool_calls == [
        ToolCall(id="toolu_1", name="find_free_slots", input={"day": "2026-12-08"})
    ]
    assert response.usage.input_tokens == 120 and response.usage.cache_read_input_tokens == 100
    assert response.usage.cache_creation_input_tokens == 0
    assert response.provider_raw is not None
    assert response.provider_raw[0]["type"] == "thinking"
    assert client.beta.messages.calls[0]["max_tokens"] == 1000


async def test_refusal_category_is_extracted() -> None:
    refusal = _message(
        content=[],
        stop_reason="refusal",
        stop_details={"type": "refusal", "category": "cyber", "explanation": None},
    )
    response = await AnthropicProvider(client=FakeClient(refusal)).complete(REQUEST)
    assert response.stop_reason == "refusal"
    assert response.refusal_category == "cyber"
