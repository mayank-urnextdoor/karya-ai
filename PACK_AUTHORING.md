# Writing a karya pack

A pack teaches karya one kind of business: a bakery, a salon, a coaching centre. It is a
Python package that exports a `Pack` object. The [`clinic`](src/karya/packs/clinic) pack is
the reference; copy its layout.

## Layout

```text
karya_bakery/                      # or src/karya/packs/bakery/ for a built-in pack
  __init__.py                      # PERSONA, workflows, handlers, setup, PACK
  tools.py                         # @tool functions + TOOLS tuple
  karya.yaml                       # sample profile written by `karya init --pack bakery`
  data/                            # sample data (CSV for the sheets fake, ...)
  demos/
    english.yaml                   # scripted, offline demo conversations
    hinglish.yaml
```

Register an external pack in its `pyproject.toml`:

```toml
[project.entry-points."karya.packs"]
bakery = "karya_bakery:PACK"
```

Built-in packs only need a module in `karya.packs` that defines `PACK`.

## Checklist

1. **Name**: lowercase `[a-z0-9_]`. Workflows become `<pack>.<workflow>`.
2. **Persona**: who the assistant is, tone, languages, and what it must never do
   (e.g. no medical/legal advice, no price promises outside the profile). Do not put
   per-request data or customer text in it.
3. **Profile keys**: read business facts from `ctx.profile` (hours, `services`,
   `policies`). Document every `services`/`policies` key your tools read in the module
   docstring and put an example in `karya.yaml`. Never hard-code a business's facts.
4. **Tools** (`@tool`):
   - one pydantic input model per tool, with `Field(description=...)` on anything the
     model must fill in;
   - the right `risk`: `read` (lookups), `write` (the business's own data), `send`
     (anything reaching a person outside the business), `money` (payments, refunds,
     discounts, credit). When unsure, pick the riskier one;
   - raise `ToolError("...")` for expected failures, written so the model can recover;
   - **enforce ownership in the tool**: a customer may only see or change their own
     orders/bookings (compare with `ctx.require_contact()`), and use the same error for
     "missing" and "not yours";
   - send only through `ctx.outbound.send(...)` or the built-in `send_message` /
     `escalate_to_owner` tools, never a connector directly. A send that only happens after
     the owner approves uses `proactive="auto"` (not `False`): the owner may approve hours
     later, when quiet hours apply again. Opted-out contacts never receive anything;
   - give every proactive send a `message_type` (`ctx.outbound.send(..., message_type=
     "appointment_reminder")` or `"message_type"` in the `send_message` input) so WhatsApp
     can use the matching approved template; reuse a name from
     `karya.outbound.MESSAGE_TYPES` where one fits;
   - number new rows with `next_sequential_id(ctx, rows, column="order_id",
     prefix="ord_")` from `karya.tools`, never `len(rows) + 1` (that repeats an id once a
     row is deleted or two runs add rows at once). When looking a row up by id for a
     customer, keep only *their* rows and refuse if more than one matches;
   - return small, JSON-friendly dicts (local times as `HH:MM`, dates as ISO).
5. **Workflows**:
   - `on_message(keywords=..., intents=..., default=...)` for conversations. Include the
     English, Hindi-in-Latin-script and Hinglish words customers actually type
     (`"kitna"`, `"kab"`, `"shift kar do"`). Exactly one message workflow per pack should be
     `default=True`. Keywords are scored by specificity (ARCHITECTURE.md section 6):
     multi-word phrases (`"site visit"`, `"kab aayega"`) and words specific to your business
     (`"awb"`, `"haircut"`) route best; stop-words such as `"where"`, `"kya"`, `"kab"` only
     decide when nothing else matched, so do not rely on them alone;
   - `on_schedule("0 18 * * *")` for proactive jobs (cron is in business time);
   - `on_event("order.ready")` for domain events pushed by connectors or `POST /events`;
   - keep `tools` minimal per workflow;
   - prefer a deterministic `handler` when no judgement is needed (reminders, receipts);
     handlers call tools via `wf.call_tool(...)` so approvals and audit still apply;
   - only pre-approve (`ApprovalPolicy.auto("send_message")`) sends the owner would
     sign off on in bulk, and say so in the workflow description. `money` tools can never be
     pre-approved;
   - make proactive handlers idempotent with `ctx.kv` (e.g. `reminder:<id>:<start>`).
6. **Escalation**: put `escalate_to_owner` on every LLM workflow and tell the persona when
   to use it (complaints, refunds, anything outside policy, anything sensitive).
7. **Stores**: if your tools need `ctx.connectors.sheets` / `.calendar`, list them in
   `required_stores` and seed them in `setup` with the core helpers, which leave real
   stores alone and work in any pack load order:

   ```python
   from karya.pack import ensure_calendar_store, ensure_sheet_tabs


   async def setup(registry: ConnectorRegistry, data_dir: Path) -> None:
       ensure_calendar_store(registry)
       ensure_sheet_tabs(registry, {"orders": ORDER_HEADERS}, data_dir=data_dir)
   ```

   Tab names are shared by all packs on one spreadsheet, so prefer names specific to
   your pack.
8. **Language**: do not write your own detection. Templated messages pick their language
   with `karya.language.language_for(ctx, contact, hint=row.get("language"))` and format it
   with `pick({"en": ..., "hi": ..., "hinglish": ...}, lang, **values)`. The engine records
   each customer's language from their inbound messages; an owner's explicit choice
   (`set_language_preference`) always wins; your record's value is only a hint.
9. **Demos**: at least one English and one Hinglish script in `demos/`. Every scripted
   model turn must be consumed (the runner fails otherwise). Show an approval and a
   compliance behaviour (opt-out or quiet hours). Use clearly fake phone numbers
   (`+9190000001xx`) and sample names.
10. **Tests**: a `tests/test_<pack>_pack.py` that runs each demo through `run_demo` and
    asserts the important lines, plus direct tests for ownership checks and tool
    validation. Everything must run offline. `karya.testing` does the plumbing:

    ```python
    from karya.testing import build_test_engine, call, last_tool_result, reply, say, sent_texts


    async def test_price_lookup() -> None:
        engine = await build_test_engine(packs=["bakery"])
        engine.provider.queue(call("price_of", item="brownie"), reply("Rs 60."))
        result = await say(engine, "brownie kitne ka hai?")
        assert result.workflow == "bakery.menu"
        assert '"price_inr": 60' in last_tool_result(engine.provider)
        assert sent_texts(engine) == ["Rs 60."]
    ```

## Demo script format

```yaml
title: "Bakery demo (Hinglish): order a cake"
start: "2026-12-07T11:00:00+05:30"     # FakeClock start, with offset
channel: whatsapp
customer: {name: Asha, phone: "+919000000150"}
steps:
  - say: "Kal ke liye 1 kg chocolate cake milega?"
    model:                               # scripted LLM turns consumed by this step
      - tool_calls:
          - {name: check_availability, input: {item: chocolate cake, day: "2026-12-08"}}
      - text: "Haan ji, kal mil jayega. ..."
  - approve: latest                      # or an id; optional `edit: {...}`, `note: ...`
  - reject: 2
  - at: "2026-12-07T18:00:00+05:30"      # move the clock, tick the scheduler, flush outbox
  - emit: {type: order.ready, raw: {order_id: ord_0001}}
```

Run it with `karya simulate --pack bakery --script hinglish`.

## Minimal example

```python
from pathlib import Path
from pydantic import BaseModel, Field
from karya import Pack, ToolContext, ToolError, Workflow, on_message, tool


class MenuQuery(BaseModel):
    item: str = Field(description="Item name as the customer wrote it")


@tool(risk="read")
async def price_of(ctx: ToolContext, args: MenuQuery) -> dict[str, object]:
    """Look up an item's price in the menu."""
    menu: dict[str, int] = ctx.profile.services.get("menu", {})
    for name, price in menu.items():
        if name.lower() == args.item.lower():
            return {"item": name, "price_inr": price}
    raise ToolError(f"{args.item!r} is not on the menu")


PACK = Pack(
    name="bakery",
    title="Bakery",
    description="Menu questions and cake orders",
    persona="You are the WhatsApp assistant of a neighbourhood bakery. ...",
    tools=(price_of,),
    workflows=(
        Workflow(
            name="menu",
            description="Prices and availability",
            trigger=on_message(keywords=["price", "kitne ka", "menu"], default=True),
            tools=("price_of", "escalate_to_owner"),
        ),
    ),
    root=Path(__file__).parent,
)
```

## Review bar

A pack is ready when: `ruff`, `mypy --strict` and its tests pass; its demos replay
offline; every `send`/`money` path either requires approval or is explicitly pre-approved
with a reason; ownership checks exist for every customer-scoped record; and nothing in the
persona or sample data claims facts about a real business.
