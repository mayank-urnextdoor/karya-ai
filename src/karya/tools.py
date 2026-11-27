"""Tools: typed, risk-labelled async functions the agent (or a workflow handler) may call.

Define a tool with the :func:`tool` decorator. The second parameter's annotation must be
a pydantic model; it becomes the JSON schema the model sees and validates every call::

    class FindSlots(BaseModel):
        day: date = Field(description="Local date, YYYY-MM-DD")

    @tool(risk="read")
    async def find_free_slots(ctx: ToolContext, args: FindSlots) -> list[Slot]:
        \"\"\"List free appointment slots on a day.\"\"\"
        ...

Return any JSON-serialisable value or pydantic model. Raise :class:`ToolError` for an
expected failure the model should see and recover from ("that slot is taken").

``risk`` drives the approval policy (:mod:`karya.approvals`):

* ``read``  - looks things up, no side effects
* ``write`` - changes the business's own data (calendar, sheet)
* ``send``  - sends something to a person outside the business
* ``money`` - moves money or creates a financial commitment
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast, get_type_hints

from pydantic import BaseModel

from karya.clock import Clock
from karya.connectors.base import ConnectorRegistry
from karya.events import Contact, Event
from karya.llm.base import ToolSpec
from karya.models import Risk
from karya.outbound import OutboundGateway
from karya.profile import BusinessProfile
from karya.storage import Database, KVStore

if TYPE_CHECKING:
    from karya.connectors.stores import Row

__all__ = [
    "AnyTool",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolHandler",
    "next_sequential_id",
    "to_jsonable",
    "tool",
]

M = TypeVar("M", bound=BaseModel)
_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class ToolError(Exception):
    """An expected, model-visible failure (bad slot, unknown appointment, ...)."""


@dataclass
class ToolContext:
    """Everything a tool handler may use. Built fresh for each run by the engine."""

    profile: BusinessProfile
    db: Database
    kv: KVStore
    connectors: ConnectorRegistry
    outbound: OutboundGateway
    clock: Clock
    workflow: str
    contact: Contact | None = None
    thread_id: str | None = None
    channel: str | None = None
    event: Event | None = None
    run_id: int | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    sender_verified: bool = True

    def now_local(self) -> datetime:
        return self.profile.local(self.clock.now())

    def require_contact(self) -> Contact:
        if self.contact is None:
            raise ToolError("this tool needs a customer conversation")
        return self.contact


def next_sequential_id(
    ctx: ToolContext, rows: Iterable[Row], *, column: str, prefix: str, width: int = 4
) -> str:
    """The next id such as ``ord_0007`` for a sheet whose ``column`` holds
    ``<prefix><number>`` ids.

    ``len(rows) + 1`` collides as soon as a row is deleted or two runs create rows at the
    same time. This takes the highest number in the sheet and the highest number this
    deployment has handed out (kept in ``ctx.kv``), plus one. Reading and bumping the
    counter happens without an ``await`` in between, so concurrent runs in one process
    always get different ids even before either row is written.
    """
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    highest = 0
    for row in rows:
        match = pattern.match(str(row.values.get(column, "")).strip())
        if match:
            highest = max(highest, int(match.group(1)))
    key = f"ids:{column}:{prefix}"
    number = max(highest, int(ctx.kv.get(key) or 0)) + 1
    ctx.kv.set(key, number)
    return f"{prefix}{number:0{width}d}"


ToolHandler = Callable[[ToolContext, M], Awaitable[Any]]


@dataclass(frozen=True)
class Tool(Generic[M]):
    name: str
    description: str
    input_model: type[M]
    handler: Callable[[ToolContext, M], Awaitable[Any]]
    risk: Risk = "read"
    summary: Callable[[M], str] | None = None

    def __post_init__(self) -> None:
        if not _NAME.match(self.name):
            raise ValueError(f"invalid tool name {self.name!r}: use [a-zA-Z0-9_-], max 64")
        if not self.description.strip():
            raise ValueError(f"tool {self.name!r} needs a description")

    def spec(self) -> ToolSpec:
        schema = self.input_model.model_json_schema()
        schema.pop("title", None)
        return ToolSpec(name=self.name, description=self.description, input_schema=schema)

    def parse(self, raw: dict[str, Any]) -> M:
        return self.input_model.model_validate(raw)

    def describe_call(self, args: M) -> str:
        """Human-readable one-liner shown to the owner in approval requests."""
        if self.summary is not None:
            return self.summary(args)
        body = json.dumps(args.model_dump(mode="json"), ensure_ascii=False)
        return f"{self.name} {body}"

    async def __call__(self, ctx: ToolContext, args: M) -> Any:
        return await self.handler(ctx, args)


AnyTool = Tool[Any]


def tool(
    *,
    name: str | None = None,
    description: str | None = None,
    risk: Risk = "read",
    summary: Callable[[Any], str] | None = None,
) -> Callable[[Callable[[ToolContext, M], Awaitable[Any]]], Tool[M]]:
    """Turn ``async def fn(ctx: ToolContext, args: SomeModel)`` into a :class:`Tool`.

    ``name`` defaults to the function name and ``description`` to its docstring.
    """

    def wrap(fn: Callable[[ToolContext, M], Awaitable[Any]]) -> Tool[M]:
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"tool {fn.__name__!r} must be an async function")
        params = list(inspect.signature(fn).parameters)
        if len(params) != 2:
            raise TypeError(f"tool {fn.__name__!r} must take (ctx, args)")
        hints = get_type_hints(fn)
        model = hints.get(params[1])
        if not (isinstance(model, type) and issubclass(model, BaseModel)):
            raise TypeError(
                f"tool {fn.__name__!r}: annotate the second parameter with a pydantic model"
            )
        doc = description or inspect.getdoc(fn) or ""
        return Tool(
            name=name or fn.__name__,
            description=doc,
            input_model=cast("type[M]", model),
            handler=fn,
            risk=risk,
            summary=summary,
        )

    return wrap


def to_jsonable(value: Any) -> Any:
    """Convert tool output (models, lists of models, datetimes) into plain JSON data."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list | tuple):
        return [to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)
