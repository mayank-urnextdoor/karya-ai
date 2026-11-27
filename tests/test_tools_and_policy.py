from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from conftest import charge, lookup, make_pack, note, notify
from karya.approvals import ApprovalPolicy
from karya.tools import ToolContext, tool


class In(BaseModel):
    x: int


def test_decorator_builds_tool_from_signature_and_docstring() -> None:
    assert lookup.name == "lookup"
    assert lookup.description == "Look something up."
    assert lookup.risk == "read"
    spec = lookup.spec()
    assert spec.input_schema["properties"]["text"]["type"] == "string"
    assert "title" not in spec.input_schema


def test_decorator_rejects_bad_handlers() -> None:
    with pytest.raises(TypeError, match="async"):

        @tool()
        def sync_fn(ctx: ToolContext, args: In) -> None:  # type: ignore[arg-type]
            """x"""

    with pytest.raises(TypeError, match="pydantic model"):

        @tool()
        async def untyped(ctx: ToolContext, args: int) -> None:  # type: ignore[type-var]
            """x"""

    with pytest.raises(ValueError, match="description"):

        @tool()
        async def no_doc(ctx: ToolContext, args: In) -> None:
            pass

    with pytest.raises(ValueError, match="invalid tool name"):

        @tool(name="has space")
        async def bad_name(ctx: ToolContext, args: In) -> None:
            """x"""


def test_describe_call_uses_summary() -> None:
    args = notify.parse({"phone": "+911", "text": "hi"})
    assert notify.describe_call(args) == "notify +911: hi"
    assert lookup.describe_call(lookup.parse({"text": "a"})) == 'lookup {"text": "a"}'


def test_default_policy_matrix() -> None:
    policy = ApprovalPolicy.default()
    assert not policy.requires_approval(lookup)
    assert not policy.requires_approval(note)
    assert policy.requires_approval(notify)
    assert policy.requires_approval(charge)


def test_auto_and_always_overrides() -> None:
    policy = ApprovalPolicy.auto("notify")
    assert not policy.requires_approval(notify)
    strict = ApprovalPolicy(always_require=frozenset({"note"}))
    assert strict.requires_approval(note)


def test_money_can_never_be_auto_approved() -> None:
    policy = ApprovalPolicy.auto("charge")
    assert policy.requires_approval(charge)
    with pytest.raises(ValueError, match="money"):
        policy.check_tools([charge])


def test_merged_overrides_from_config() -> None:
    base = ApprovalPolicy.auto("notify")
    merged = base.merged(always_require=["notify"])
    assert merged.requires_approval(notify)
    relaxed = ApprovalPolicy.default().merged(auto_approve=["notify"])
    assert not relaxed.requires_approval(notify)


def test_policy_rejects_contradiction() -> None:
    with pytest.raises(ValidationError):
        ApprovalPolicy(auto_approve=frozenset({"x"}), always_require=frozenset({"x"}))


def test_pack_rejects_duplicate_tools() -> None:
    pack = make_pack()
    with pytest.raises(ValueError, match="duplicate"):
        type(pack)(
            name="dup",
            title="t",
            description="d",
            persona="p",
            tools=(lookup, lookup),
            workflows=(),
            root=pack.root,
        )
