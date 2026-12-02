# Architecture

This document is the contract for everything built on top of the karya core: packs,
connectors, stores and the dashboard. Names listed here are the stable public surface of
0.x; anything else (underscore-prefixed helpers, module internals) may change.

```text
Channel ─Event─▶ Engine ─▶ consent check ─▶ Router ─▶ Workflow
                                                       ├─ LLM: AgentRuntime ◀─▶ LLMProvider
                                                       └─ deterministic: handler
                          both call tools through ─▶ ToolGate (allowlist + ApprovalPolicy)
                                                       ├─ run tool ─▶ stores / OutboundGateway ─▶ Connector
                                                       └─ Approval (pending) ─▶ owner decides ─▶ run tool
Scheduler ─cron─▶ Engine.run_scheduled         everything ─▶ Database (runs, messages, audit, kv)
```

## 1. Events — `karya.events`

```python
class Contact(BaseModel, frozen=True):
    phone: str | None
    email: str | None
    name: str | None
    key: str  # "phone:+91..." | "email:..." - identity used by storage
    display: str


class Attachment(BaseModel, frozen=True):
    kind: str
    url: str | None
    mime_type: str | None
    filename: str | None
    caption: str | None


class Event(BaseModel):
    id: str  # "evt_<hex>"
    type: str = "message"  # "message" | "schedule" | domain events e.g. "appointment.completed"
    channel: str  # whatsapp | email | sheet | calendar | schedule | simulator | system | ...
    contact: Contact | None
    text: str  # UNTRUSTED customer text
    attachments: list[Attachment]
    raw: dict[str, Any]  # provider payload / domain event data
    received_at: datetime  # aware
    thread_id: str | None  # defaults to f"{channel}:{contact.key}"
    sender_verified: bool = True  # False: channel could not authenticate the sender
```

Connectors create `Event(type="message", channel=<connector name>, ...)`. Anything else
that should trigger an `on_event` workflow pushes `Event(type="<domain.event>", channel="system")`
via `Engine.handle_event` or `POST /events`.

## 2. Business profile and config — `karya.profile`

`karya.yaml` parses into `KaryaConfig`:

| key | type | notes |
| --- | --- | --- |
| `pack` / `packs` | `str \| list[str]` | packs to load; order does not matter (see section 6) |
| `business` | `BusinessProfile` | see below |
| `compliance` | `ComplianceSettings` | opt-out/opt-in keywords, `quiet_hours {start, end}`, `max_outbound_per_contact_per_hour`, `reactive_window_minutes` (60), `max_inbound_chars` (4000), `max_inbound_runs_per_contact_per_hour` (20) |
| `llm` | `LLMSettings` | `provider: anthropic\|scripted`, `model` (default `claude-sonnet-5-5`), `max_tokens`, `max_steps`, `effort`, `server_side_fallback` |
| `storage` | `StorageSettings` | `path` (relative to the yaml) |
| `connectors` | `ConnectorsConfig` | `whatsapp: fake\|cloud_api`, `email: fake\|imap_smtp`, `sheets: memory\|google`, `calendar: memory\|google`; see below |
| `workflows` | `dict[str, WorkflowOverride]` | `{auto_approve: [...], always_require: [...], enabled: bool}` per qualified workflow name |

`connectors:` picks the implementation behind each channel and store. Each entry is a
provider name or a mapping `{provider: ..., <options>}`; extra keys are non-secret options
passed to the implementation (`templates` for WhatsApp, `spreadsheet_id` / `calendar_id`
for Google, ...). Secrets always come from environment variables. Unconfigured channels
keep the offline fakes, and unconfigured stores are left to the packs' `setup` hooks
(in-memory). `build_registry(settings, *, clock, db, profile)` in `karya.bootstrap` turns
the section into a `ConnectorRegistry`; setup guides are in `docs/connectors/`.

```yaml
connectors:
  whatsapp:
    provider: cloud_api
    templates:                      # keyed by message_type, see section 10
      default: {name: karya_update, language: en, body_params: ["{name}", "{text}"]}
      appointment_reminder: {name: appointment_reminder, language: en, body_params: ["{name}", "{text}"]}
  email: imap_smtp
  sheets: {provider: google, spreadsheet_id: "1AbC..."}
  calendar: memory
```

```python
class BusinessProfile(BaseModel):
    name: str; type: str = "business"; description: str = ""
    timezone: str = "Asia/Kolkata"
    languages: list[Literal["en", "hi", "hinglish"]] = ["en"]
    hours: dict[str, list[str]]        # {"mon": ["10:00-13:00", "17:00-20:00"], "sun": []}
    address: str; maps_url: str | None; phone: str | None
    services: dict[str, Any]           # free-form: menu, catalog, fees - packs document their keys
    policies: dict[str, Any]           # free-form
    owner: Contact; owner_channel: str = "whatsapp"
    # helpers
    tz -> ZoneInfo; local(dt) -> datetime; windows_on(date) -> list[TimeWindow]
    is_open(dt) -> bool; next_local_time(after, at) -> datetime; hours_summary() -> str

load_config(path) -> KaryaConfig
load_profile(path) -> BusinessProfile
```

## 3. Tools — `karya.tools`

```python
Risk = Literal["read", "write", "send", "money"]          # karya.models

@tool(*, name=None, description=None, risk="read", summary: Callable[[Model], str] | None = None)
async def my_tool(ctx: ToolContext, args: MyInputModel) -> Any: ...
# -> Tool[MyInputModel]

@dataclass(frozen=True)
class Tool(Generic[M]):
    name; description; input_model: type[M]; handler; risk: Risk; summary
    spec() -> ToolSpec; parse(raw: dict) -> M; describe_call(args) -> str

@dataclass
class ToolContext:
    profile: BusinessProfile; db: Database; kv: KVStore          # kv is namespaced per pack
    connectors: ConnectorRegistry; outbound: OutboundGateway; clock: Clock
    workflow: str; contact: Contact | None; thread_id: str | None; channel: str | None
    event: Event | None; run_id: int | None; extras: dict[str, Any]
    sender_verified: bool = True                  # from the event; see section 4
    now_local() -> datetime; require_contact() -> Contact

class ToolError(Exception)   # expected failure; message is shown to the model

next_sequential_id(ctx, rows, *, column, prefix, width=4) -> str   # e.g. "ord_0007"
```

Rules: the handler's second parameter **must** be annotated with a pydantic model (resolved
with `typing.get_type_hints`, so import it at runtime, not under `TYPE_CHECKING`). Return
JSON-serialisable data or pydantic models. Tools that send must go through `ctx.outbound`,
never a connector directly. Built-in tools (`karya.builtin_tools`): `send_message` (send)
and `escalate_to_owner` (send; on approval sends the owner-edited `draft_reply`).

## 4. Approvals — `karya.approvals`, `karya.models.Approval`

```python
class ApprovalPolicy(BaseModel, frozen=True):
    require_for: frozenset[Risk] = {"send", "money"}
    auto_approve: frozenset[str] = ()        # tool names pre-approved by the owner
    always_require: frozenset[str] = ()
    default() / auto(*tool_names) / merged(auto_approve=..., always_require=...)
    requires_approval(tool) -> bool          # money is ALWAYS True
    check_tools(tools)                       # raises if a money tool is auto-approved

class ToolGate:
    async call(ctx, name, raw_input, *, allowed, policy, tool_call_id=None) -> ToolOutcome
    async execute(ctx, tool, args, *, actor) -> ToolOutcome          # policy already satisfied

class ToolOutcome(BaseModel):
    status: Literal["ok", "error", "pending_approval", "not_allowed"]
    tool: str; output: Any; error: str | None; approval_id: int | None
    model_text() -> str

class Approval(BaseModel):          # karya.models
    id; status: Literal["pending", "executed", "rejected", "failed"]
    workflow; tool; risk; proposed_input; final_input; summary
    run_id; tool_call_id; contact_id; thread_id
    created_at; decided_at; decided_by; note; result; edited -> bool
```

Lifecycle: `ToolGate.call` validates input, then either executes or stores a `pending`
approval and returns `PENDING_OWNER_APPROVAL` to the model (nothing is executed). When
`ctx.sender_verified` is false (the channel could not authenticate the sender, e.g. email
that failed DMARC/DKIM), every non-`read` tool call needs approval whatever the policy
says; its summary starts with `[sender not verified]`, and a run resumed after such an
approval stays restricted. The owner
decides with `Engine.approve(id, *, actor="owner", edited_input=None, note=None)` (edited
input is re-validated against the tool model; the claim is atomic so a decision is
single-use) or `Engine.reject(id, *, actor, note)`. Afterwards the outcome is recorded as a
run step; if the workflow has `resume_after_approval=True` the original LLM run continues
with the decision as a new turn (reply `NO_REPLY` to stay silent). Every request/decision is
written to the audit log and the owner is notified on `profile.owner_channel`.

## 5. Agent runtime and LLM providers — `karya.agent`, `karya.llm`

```python
class LLMProvider(Protocol):
    name: str
    async def complete(self, request: LLMRequest) -> LLMResponse

LLMRequest(model, system, messages: list[ChatMessage], tools: list[ToolSpec], max_tokens, metadata)
LLMResponse(content: list[TextBlock | ToolCall], stop_reason, usage: Usage, model,
            provider_raw: list[dict] | None, refusal_category: str | None)
ChatMessage(role: "user" | "assistant", content: list[TextBlock | ToolCall | ToolResultBlock],
            provider_raw: list[dict] | None)
StopReason = "end_turn" | "tool_use" | "max_tokens" | "stop_sequence" | "refusal" | "pause_turn" | "other"

AnthropicProvider(*, api_key=None, effort="medium", server_side_fallback=True,
                  prompt_caching=True, client=None)
ScriptedProvider(turns=())   # .queue(*turns), .requests, .remaining; raises ScriptExhaustedError
estimate_cost(model, usage) -> float; register_price(model, ModelPrice)

class AgentRuntime:
    def __init__(self, provider, gate, *, model, max_tokens=4096, max_steps=8)
    async def run(ctx, *, system, messages, allowed_tools, policy, max_steps=None) -> AgentResult
AgentResult(status: RunStatus, reply, stop_reason, approval_ids, messages, needs_owner)
```

`AnthropicProvider` uses the official SDK's beta Messages endpoint (`client.beta.messages.create`)
so it can enable server-side refusal fallbacks (`fallbacks="default"`); assistant turns are
echoed back verbatim to preserve thinking blocks; `output_config.effort` is configurable;
top-level `cache_control` caches the stable prefix (tools + system prompt). The system
prompt (`karya.prompts.build_system_prompt`) is persona + business profile + safety rules +
workflow instructions and contains no per-request data. Customer text is placed in user
turns via `wrap_untrusted` behind a trusted `turn_header` with the local time and the
contact's display name, cleaned by `safe_display_name` (section 14); tool output is
wrapped in `<tool_output>`. Stop handling: `refusal` -> safe reply + owner notified;
`max_tokens` -> partial text; step limit -> safe reply + owner notified; `pause_turn` ->
continue. Usage and estimated cost (`karya.llm.pricing`, list prices as of Nov 2026) are
accumulated on the run.

## 6. Workflows and routing — `karya.workflows`

```python
on_message(*, keywords=(), intents=(), channels=(), default=False, priority=0) -> OnMessage
on_schedule(cron: str) -> OnSchedule           # evaluated in the business timezone
on_event(event_type: str) -> OnEvent

@dataclass(frozen=True)
class Workflow:
    name: str; description: str; trigger: OnMessage | OnSchedule | OnEvent
    tools: tuple[str, ...] = ()                # allowlist
    approval: ApprovalPolicy = ApprovalPolicy()
    instructions: str = ""                     # LLM workflows
    handler: Callable[[WorkflowContext], Awaitable[str | None]] | None = None   # deterministic
    max_steps: int | None = None; sticky_minutes: int = 30; resume_after_approval: bool = False

WorkflowContext(tool_ctx: ToolContext, event: Event, call_tool: async (name, input) -> ToolOutcome)

class Router:
    def __init__(self, workflows, *, db=None, classifier: IntentClassifier | None = None,
                 is_enabled: Callable[[str], bool] | None = None,
                 tie_breaker: IntentClassifier | None = None, primary_pack: str | None = None)
    async route(event, *, now=None) -> Route | None          # Route(workflow, reason)
    score_keywords(text, candidates) -> list[KeywordScore]   # best first
    for_event_type(type) -> list[Workflow]; scheduled() -> list[Workflow]
class IntentClassifier(Protocol): async classify(text, labels) -> str | None
LLMIntentClassifier(provider, model)
keyword_specificity(keyword) -> float; STOP_WORDS: frozenset[str]
```

Message routing order: keyword match -> thread stickiness (same thread, last workflow,
within `sticky_minutes`) -> optional intent `classifier` -> the `default=True` workflow.
Inside an engine, workflow names are qualified as `<pack>.<name>`. Route reasons:
`keyword`, `keyword+intent`, `thread`, `intent:<label>`, `default`, `event:<type>`.

**Keyword scoring.** Keywords match as whole words/phrases on normalised text. A match is
not just counted: each matched keyword adds `specificity / frequency`, where
`specificity` is 1 per content word plus 0.5 per stop-word inside a phrase
(`"site visit"` 2, `"kitni fees"` 1.5, `"fees"` 1) and only 0.1 for a keyword made solely of
stop-words (`"where"`, `"where is"`, `"kya"`, `"hai"`, `"kab"`, `"kitna"` ...), and
`frequency` is the number of active workflows listing that keyword (`"book"` in three
packs counts a third). So stop-words decide only when nothing more specific matched.

**Ties** (equal score) are broken by trigger `priority`, then by the `tie_breaker`
classifier if one is set (it is asked to choose between the tied workflows only, labelled
`<pack>_<workflow>`; errors or unknown answers fall through), then by the *primary pack*,
then by workflow name. `build_engine` sets `tie_breaker` to an `LLMIntentClassifier` when
several packs are loaded on a real provider; with the scripted provider (tests, demos)
routing stays fully deterministic. The same primary-pack/name order picks among several
`default=True` workflows.

**One business per deployment.** A deployment normally runs one pack. Loading several
packs in one engine is supported, mainly for tests and demos: tools must not clash, tabs
are shared (section 7) and routing is as above. The `Engine` sorts packs by name, so the
order of `packs:` in `karya.yaml` changes nothing; the *primary pack* is the only pack, or
the one whose name equals `business.type` (`type: retail`).

**Runtime on/off switch.** `Engine.set_workflow_enabled(name, enabled, *, actor="owner")`
switches a loaded workflow off or on without a restart (the dashboard's Workflows page
uses it). The set is persisted in the `core` KV namespace (`workflows.disabled`) and
audited (`workflow.enabled` / `workflow.disabled`). The router (`is_enabled`), domain
events and the scheduler skip disabled workflows; approvals already pending stay
decidable. `Engine.disabled_workflows()` and `Engine.is_workflow_enabled(name)` read it.
`workflows.<name>.enabled: false` in `karya.yaml` instead removes the workflow at load.

## 7. Packs — `karya.pack`

```python
@dataclass(frozen=True)
class Pack:
    name; title; description; persona: str
    tools: tuple[Tool, ...]; workflows: tuple[Workflow, ...]
    root: Path                       # holds karya.yaml, data/, demos/
    setup: Callable[[ConnectorRegistry, Path], Awaitable[None]] | None = None
    required_stores: tuple[str, ...] = (); languages = ("en",); tags = ()
    profile_template -> Path; data_dir -> Path; demos_dir -> Path
    demo_scripts() -> dict[str, Path]; qualified(workflow) -> str

discover_packs() -> dict[str, Pack]     # karya.packs.* modules with PACK + entry points "karya.packs"
get_pack(name) -> Pack

ensure_sheet_tabs(registry, {tab: headers | (headers, rows)}, *, data_dir=None) -> list[str]
ensure_calendar_store(registry) -> None
```

Seeding helpers for `setup` hooks. `ensure_sheet_tabs` registers an `InMemorySheetsStore`
if no `sheets` store exists, then adds each **missing** tab, from `data_dir/<tab>.csv` when
that file exists, else from the given headers (and rows). Existing tabs are left untouched,
so it is idempotent and works whatever order packs are loaded in. A real store (Google
Sheets) is never seeded: its tabs belong to the owner. Two packs using the same tab name
with different columns are logged as a warning; it only matters when such packs share one
in-memory store. The built-in packs use distinct tab names (restaurant's takeaway orders
live in `takeaway_orders`, retail's orders in `orders`).

Demo scripts (`karya.demo`): `load_demo(path) -> DemoScript`,
`await run_demo(pack, script, *, echo=None) -> DemoResult` (fails if a scripted model turn is
left unused). See [PACK_AUTHORING.md](PACK_AUTHORING.md).

### Language — `karya.language`

```python
Lang = Literal["en", "hi", "hinglish"]
detect_language(text) -> Lang | None          # None when too short to tell ("ok", "STOP")
event_language(event) -> Lang | None
language_for(ctx_or_db, contact, *, hint=None, profile=None) -> Lang
remember_language(ctx_or_db, contact, language, *, explicit=False) -> Lang | None
set_language_preference(ctx_or_db, contact, language | None)   # owner's choice; None clears
language_preference(ctx_or_db, contact) -> Lang | None
detected_language(ctx_or_db, contact) -> Lang | None
record_inbound_language(db, contact, text) -> Lang | None      # the engine hook
pick(templates: {lang: str}, lang, **values) -> str; by_language(lang, *, en, hi, hinglish)
```

The one place that decides which language a templated message is written in.
`language_for` precedence, first hit wins:

1. **owner preference** - explicit, never overwritten by detection;
2. **detected** - from the contact's own most recent inbound message that was long
   enough to tell;
3. **hint** - from the pack's records (e.g. a sheet `language` column, often filled
   automatically);
4. **profile default** - the first of `business.languages`, else `en`.

The
engine calls `record_inbound_language` for every inbound message before routing, so
scheduled and event-driven workflows of every pack follow what the customer writes.
Values live in the `language` KV namespace (`owner:<contact key>`,
`detected:<contact key>`); older databases fall back to scanning recent inbound messages.
Detection is a deterministic heuristic: Devanagari -> `hi`; enough common Hindi words in
Latin script -> `hinglish`; three or more other words -> `en`.

## 8. Storage — `karya.storage`

`Database(path=":memory:", *, clock=None)` with repositories:

| attribute | key methods |
| --- | --- |
| `contacts` | `upsert(Contact) -> ContactRecord`, `get(id)`, `by_key(key)`, `list_all()` |
| `optouts` | `opt_out(contact_id, keyword=None)`, `opt_in(contact_id)`, `is_opted_out(contact_id)` |
| `threads` | `touch(thread_id, contact_id, channel)`, `set_last_workflow`, `last_workflow`, `channel` |
| `messages` | `add(thread_id, contact_id, direction, channel, text, *, run_id, status)`, `history(thread_id, limit)`, `count_outbound_since` |
| `runs` | `start(...) -> id`, `add_step(run_id, kind, name, payload)`, `add_usage(...)`, `save_transcript`, `finish(run_id, status, ...)`, `get`, `list_all`, `steps` |
| `approvals` | `create(...)`, `get`, `list_all(status=None)`, `claim(id) -> bool`, `resolve(...)` |
| `audit` | `record(actor, action, *, subject=None, **details)`, `list_all(limit, action_prefix)` |
| `outbox` | `enqueue(..., message_type=None)`, `due(now)`, `mark(id, status)`, `list_all()` |
| `schedules` | `last_fired(workflow)`, `set_last_fired(workflow, when)` |
| `kv(namespace)` | `KVStore.get(key, default)`, `set`, `delete`, `keys(prefix)` |

Plain `sqlite3`, WAL for file databases, timestamps from the injected clock. Records are
pydantic models in `karya.models`. Calls are synchronous short transactions. New columns
are added to existing databases on open (`outbox.message_type`).
Tables, indexes, hot query paths and the schema-change checklist: [DB_ARCHITECTURE.md](DB_ARCHITECTURE.md).

## 9. Connectors and stores — `karya.connectors`

```python
EventSink = Callable[[Event], Awaitable[Any]]

class Connector(Protocol):
    name: str                                            # == Event.channel it produces
    async def start(self, sink: EventSink) -> None
    async def stop(self) -> None
    async def send(self, contact: Contact, message: OutboundMessage) -> SendReceipt
    def webhook_router(self) -> fastapi.APIRouter | None # mounted at /webhooks/<name>

OutboundMessage(text, subject=None, thread_id=None, template=None, metadata={})
SendReceipt(ok, channel, provider_message_id=None, error=None)

class ConnectorRegistry:
    register(connector); get(name); has(name); connectors()
    register_store(name, store); has_store(name); store(name) -> object
    sheets -> SheetsStore; calendar -> CalendarStore

class SheetsStore(Protocol):
    async headers(sheet) -> list[str]; async read_rows(sheet) -> list[Row]
    async find_rows(sheet, **match) -> list[Row]          # case-insensitive equality
    async append_row(sheet, values: dict[str, str]) -> Row
    async update_row(sheet, index: int, changes: dict[str, str]) -> Row
Row(index: int, values: dict[str, str])                  # index: 0-based data row, stable

class CalendarStore(Protocol):
    async list_events(start, end, *, include_cancelled=False) -> list[CalendarEvent]
    async get_event(event_id) -> CalendarEvent | None
    async create_event(NewCalendarEvent) -> CalendarEvent
    async update_event(event_id, CalendarEventUpdate) -> CalendarEvent
    async find_free_slots(day, *, windows, duration, tz, not_before=None) -> list[Slot]
compute_free_slots(day, *, windows, duration, tz, busy, not_before=None, step=None) -> list[Slot]
```

Implemented now: `SimulatorConnector`, `FakeWhatsAppConnector`, `FakeEmailConnector`
(record sends in `.sent`, `receive(contact, text)` simulates inbound), `InMemorySheetsStore`
(`load_csv`, `create_sheet`, `has_sheet`, `add_rows`), `InMemoryCalendarStore` (ids
`apt_0001`, ...), and the real `WhatsAppCloudConnector`, `ImapSmtpConnector`,
`GoogleSheetsStore` and `GoogleCalendarStore` (selected in `connectors:`, section 2). Real
implementations must: verify webhook signatures inside their router; map provider ids to
`Contact` (E.164 phones); never enforce business rules themselves (the gateway does);
return `SendReceipt(ok=False, error=...)` instead of raising for delivery failures.

## 10. Compliance — `karya.compliance`, `karya.outbound`

```python
classify_consent(text, settings) -> "opt_out" | "opt_in" | None   # short messages only
in_quiet_hours(moment, profile, settings) -> bool
next_allowed_send_time(moment, profile, settings) -> datetime
redact(text) -> str; RedactingFilter; install_log_redaction(handler=None)
uvicorn_log_config() -> dict      # uvicorn's logging config with RedactingFilter added

class OutboundGateway:
    async send(contact, text, *, channel, proactive: bool | "auto", thread_id=None,
               run_id=None, workflow=None, subject=None, message_type=None, metadata=None,
               consent_reply=False) -> SendOutcome
    is_reactive(record: ContactRecord) -> bool   # wrote within reactive_window_minutes
    async flush_outbox() -> list[SendOutcome]
    async notify_owner(text) -> SendOutcome | None
SendOutcome(status: "sent" | "deferred" | "blocked" | "failed", reason, channel, message_id, outbox_id)
```

Order of checks: opt-out (everything except the engine's opt-out confirmation,
`consent_reply=True`) -> quiet hours (proactive only; queued to the outbox) -> rate limit
(all outbound) -> connector. Inbound consent commands are handled before routing and never
reach the model.

`proactive="auto"` is for sends that may happen long after the customer wrote: the
`escalate_to_owner` reply and pack tools such as `confirm_takeaway_order` (both run when
the owner approves), a resumed run's reply and manual dashboard replies. It counts as
reactive only if the contact sent a message within `compliance.reactive_window_minutes`
(default 60), otherwise it is proactive and quiet hours apply. Pack tools whose sends need
approval should use `"auto"` rather than `False`.

**Message types.** `message_type` (`[a-z0-9_]`, max 40) says what kind of message a send
is; it reaches the connector as `OutboundMessage.metadata["message_type"]` (with any
`metadata` given), survives quiet-hours deferral in the outbox, and is recorded in the
audit log. The WhatsApp connector uses it to pick the approved template
`connectors.whatsapp.templates.<message_type>` outside the 24-hour window, falling back to
`default`. The `send_message` tool accepts `message_type`; owner notifications are typed
`owner_alert`. `karya.outbound.MESSAGE_TYPES` lists the types the built-in packs use:
`appointment_reminder`, `fee_reminder`, `payment_reminder`, `deadline_reminder`,
`order_update`, `delivery_update`, `back_in_stock`, `feedback_request`, `review_reply`,
`announcement`, `staff_update`, `owner_alert`, `marketing`.

## 11. Scheduler — `karya.scheduler`

`Scheduler(engine, *, clock=None, interval_seconds=30.0)` with `await tick()`,
`run_forever()`, `stop()`, `next_fire_times()`. Cron is evaluated in the business timezone;
the last fire per workflow is persisted; missed occurrences are coalesced into one run; the
outbox is flushed on every tick.

## 12. Engine, app and CLI — `karya.engine`, `karya.app`, `karya.cli`, `karya.bootstrap`

```python
class Engine:
    def __init__(self, *, profile, packs, db, provider, connectors, clock=None, compliance=None,
                 llm=None, workflow_overrides=None, classifier=None, tie_breaker=None,
                 data_dir=None, history_limit=20)
    packs (sorted by name); primary_pack: str | None
    tools: dict[str, Tool]; workflows: dict[str, Workflow]; router; gate; outbound; runtime
    async setup(); async start(); async stop()
    set_workflow_enabled(name, enabled, *, actor="owner"); is_workflow_enabled(name)
    disabled_workflows() -> set[str]
    async handle_event(event) -> EngineResult
    async run_workflow(workflow, event) -> EngineResult
    async run_scheduled(workflow_name, fired_at) -> EngineResult
    async approve(...) -> Approval; async reject(...) -> Approval; pending_approvals()
    tool_context(workflow, *, contact, thread_id, channel, event, run_id) -> ToolContext
EngineResult(event_id, workflow, route_reason, run_id, status, reply, sends, approval_ids, consent)

build_engine(config, *, base_dir, provider=None, clock=None, db=None, connectors=None, classifier=None)
build_registry(settings: ConnectorsConfig, *, clock, db, profile, on_send=None) -> ConnectorRegistry
default_registry(clock, *, on_send=None) -> ConnectorRegistry
create_app(engine, *, scheduler=None, admin_token=None, dashboard=True, trust_proxy=None)
    -> FastAPI   # AdminTokenError if admin_token < 24 chars; trust_proxy: KARYA_TRUST_PROXY
```

`karya` (the CLI) reconfigures stdout/stderr to UTF-8 with `errors="replace"` at start, so
Hindi text prints on consoles with a legacy code page (cp1252) instead of crashing.

## 13. Testing helpers — `karya.testing`

```python
await build_test_engine(packs=("clinic",), *, clock=None, provider=None, config=None,
                        workflow_overrides=None, setup=True) -> Engine
await say(engine, text, *, contact=TEST_CUSTOMER, channel="whatsapp") -> EngineResult
sent_texts(engine, channel="whatsapp", *, contact=None) -> list[str]
call(name, **input); calls((name, input), ...); reply(text); scripted(*turns) -> ScriptedProvider
tool_results(provider | run_record | messages, *, unwrap=True) -> list[str]
last_tool_result(source) -> str; tool_result_json(source, index=-1) -> Any
unwrap_tool_output(content) -> str
DEFAULT_START   # Monday 7 Dec 2026, 10:00 IST
```

Shipped with the package for pack authors: an offline engine (FakeClock, in-memory
database, recording fakes, `ScriptedProvider` at `engine.provider`), and helpers that read
what the "model" was shown without hand-unwrapping `<tool_output>` tags.

HTTP routes are listed in `karya/app.py`; admin routes need `Authorization: Bearer
$KARYA_ADMIN_TOKEN` and are disabled (503) when it is unset. The dashboard should be built
on these routes and on `Database` read methods.

## 14. Security model

Inbound content is hostile until proven otherwise. The rules below hold in the core, so
packs and connectors get them without extra code.

- **Thread isolation.** A thread id may be derived from data the sender controls (email
  `References`). The email connector only reuses a thread for the address that started it
  (others get `email:<root>#<sender>`), and the engine's conversation history for a run
  only contains messages from or to the run's own contact
  (`MessageRepo.history(..., contact_id=...)`).
- **Display names are untrusted.** WhatsApp profile names and email `From` names are
  chosen by the sender. `karya.prompts.safe_display_name` removes control characters and
  line breaks, the `[karya]` marker and `<>[]{}`, collapses whitespace and caps the name at
  40 characters before `turn_header` puts it, quoted, on the trusted line.
- **Opt-out is absolute; late replies are proactive.** Nothing but the opt-out
  confirmation reaches an opted-out contact, whatever path the send takes (immediate reply,
  approval, resumed run, dashboard). Sends that wait for the owner use `proactive="auto"`,
  so a reply approved the next morning respects quiet hours (section 10).
- **Unauthenticated senders.** Email `From:` can be forged, and packs check ownership
  against the sender's address. The email connector marks mail without a trusted
  `dmarc=pass` / aligned `dkim=pass` as `Event.sender_verified=False`, and the tool gate
  then requires the owner's approval for every `write`, `send` and `money` call in that run
  (generic, no pack code). Set `connectors.email.trusted_authserv_ids` to your provider's
  authserv-id; see docs/connectors/email.md.
- **Bounded inbound cost.** Inbound text longer than `compliance.max_inbound_chars`
  (4000) is cut (with a `[message truncated]` marker, audited `inbound.truncated`) before it
  is stored or shown to the model. Past `compliance.max_inbound_runs_per_contact_per_hour`
  (20) runs for one contact, further messages are stored but start no model run; once an
  hour the contact gets a holding reply and the owner an alert (audited
  `inbound.budget_exceeded`). The engine runs one message at a time per thread (a
  per-thread `asyncio.Lock`), and the WhatsApp webhook handles at most
  `max_concurrent_events` (8) events at once.
- **Admin authentication.** `KARYA_ADMIN_TOKEN` must be at least 24 characters
  (`karya.security.check_admin_token`). Secrets are compared as UTF-8 bytes in constant
  time (`constant_time_equals`). Failed bearer tokens and dashboard logins share a
  `FailureLimiter`: 5 failures per client per 5 minutes, plus a global cap of 100; the
  client key is the peer address, or the last `X-Forwarded-For` hop with
  `KARYA_TRUST_PROXY=1` (see docs/dashboard.md for the trade-off).
- **Ids and duplicates.** Packs number new rows with `karya.tools.next_sequential_id`
  (highest id in the sheet or handed out before, plus one; never `len(rows) + 1`), and
  ownership lookups filter rows by owner and refuse an id that matches more than one of
  the customer's rows instead of taking the first.
- **Nothing public to learn, nothing personal in logs.** `GET /health` returns only
  `{"status": "ok"}`; the business name, packs and workflows are at `GET /health/details`
  behind the admin token. `karya run` installs `RedactingFilter` on the root handlers and,
  through `uvicorn_log_config()`, on uvicorn's own error and access log handlers (request
  paths can contain phone numbers). Redaction is always on.
- **Inbox robustness.** The email connector parses each header defensively and flags mail
  it still cannot process with `$KaryaFailed` (audited as `email.unprocessable`), so bad
  mail can never block the mail behind it.

## Known limitations (0.1)

- Fake connectors/stores keep state in memory; `karya approvals approve` in a separate
  process cannot see the in-memory calendar of a running `karya run`. Use the HTTP API
  until real stores exist.
- Storage is single-process SQLite.
- The Anthropic request path is unit-tested against SDK types offline; it has not been run
  against the live API in CI (no key in CI by design).
- Pricing is an estimate from list prices; it is not a bill.
