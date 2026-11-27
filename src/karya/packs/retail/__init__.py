"""Retail pack: a neighbourhood shop's WhatsApp counter (kirana / small store with delivery).

Workflows
---------
``retail.orders``         order status (own orders only), price and availability from the
                          stock sheet, "tell me when it's back" sign-ups (LLM, default route)
``retail.returns``        return / refund requests: eligibility check, then a ``money``
                          refund that always waits for the owner (LLM, resumes after the
                          owner decides so the customer hears the outcome)
``retail.low_stock``      09:00 daily: tell the owner which items hit their reorder level,
                          once per low-stock episode (deterministic, owner-only message)
``retail.back_in_stock``  on ``stock.restocked`` ``{sku, qty}``: update the sheet and propose
                          one message to each customer who asked for that item, in their
                          language (deterministic; the owner approves each message)

Profile keys read (see ``karya.yaml``): ``policies.return_window_days`` (default 2),
``policies.returns``, ``policies.refund_timeline``.

Push ``stock.restocked`` from your stock app or with ``POST /events``::

    {"type": "stock.restocked", "raw": {"sku": "S003", "qty": 25}}

Language: back-in-stock messages use the language stored on the waitlist row (detected
from the customer's messages when they signed up, editable by the owner), see
:mod:`karya.packs.retail.language`.
"""

from __future__ import annotations

from pathlib import Path

from karya.connectors.base import ConnectorRegistry
from karya.connectors.stores import InMemorySheetsStore
from karya.events import Contact
from karya.pack import Pack
from karya.packs.retail.language import Lang, contact_language
from karya.packs.retail.tools import (
    ORDER_HEADERS,
    ORDERS,
    STOCK,
    STOCK_HEADERS,
    TOOLS,
    WAITLIST,
    WAITLIST_HEADERS,
)
from karya.workflows import Workflow, WorkflowContext, on_event, on_message, on_schedule

ROOT = Path(__file__).parent

PERSONA = """\
You are the WhatsApp assistant of a neighbourhood grocery and general store in India.
You tell customers the status of their orders, prices and availability from the shop's
stock sheet, and take return or refund requests to the owner. You are polite, quick and
plain-spoken. Reply in the language of the customer's latest message: English, Hindi,
or Hinglish (Hindi in Latin script); use "ji" naturally in Hindi or Hinglish.

Hard rules:
- Quote only prices that check_shop_items returned. Never offer a discount, coupon, free
  item or a different price, and never invent stock: if an item is not found, say so.
- No false urgency or pressure ("only 2 left", "offer ends tonight"): never say it.
- Order details come only from retail_order_status or list_my_retail_orders. If a tool says an order
  is not found for this number, say you could not find it for their number; never
  confirm whether that order exists for someone else.
- Refunds and returns: never promise a refund. Use the returns workflow tools; the
  owner approves every refund.
- Complaints about staff, delivery behaviour or quality beyond a simple return, and
  anyone asking for a person: call escalate_to_owner (category "complaint" or "other").
- Do not give health or medical claims about products.
"""

ORDERS_INSTRUCTIONS = """\
- For "where is my order" call retail_order_status with the id they give, or
  list_my_retail_orders if they did not give one. Report status and eta in one short message.
- For price or availability call check_shop_items with every item they asked about, in one
  call. Give the price in rupees with the unit, e.g. "Rs 245 for 5 kg".
- If an item is out of stock, offer to message them once when it is back. Call
  notify_when_back_in_stock only after they say yes.
- New orders are taken by the shop staff: tell them to send the list and the team will
  confirm the total.
"""

RETURNS_INSTRUCTIONS = """\
- Find the order (order id from the customer, or list_my_retail_orders) and call
  retail_return_eligibility first.
- If eligible, call request_retail_refund with the amount for the affected items only (never
  more than max_refund_inr) and a short reason. It needs the owner's approval: tell the
  customer the owner will confirm shortly. Do not promise the money.
- If not eligible, explain the reason and the returns policy politely, and offer to
  pass the matter to the owner with escalate_to_owner.
- After the owner decides you will get a note: tell the customer the outcome in their
  language (include the refund timeline if approved). If the owner rejected it, say so
  kindly and mention the owner's note if it helps the customer.
"""

BACK_IN_STOCK_TEXT: dict[Lang, str] = {
    "en": (
        "Hi {name}, {item} is back in stock at {business}: Rs {price} per {unit}. Reply here "
        "if you'd like us to keep one for you. You asked us to tell you once, so this is "
        "the only message about it."
    ),
    "hinglish": (
        "Namaste {name} ji, {business} mein {item} wapas aa gaya hai: Rs {price} per {unit}. "
        "Aapke liye rakhna ho to yahin reply kijiye. Aapne ek baar batane ko kaha tha, "
        "is bare mein yahi ek message hai."
    ),
    "hi": (
        "नमस्ते {name} जी, {business} में {item} फिर से उपलब्ध है: Rs {price} प्रति {unit}। "
        "आपके लिए रखना हो तो यहीं जवाब दें। आपने एक बार बताने को कहा था, इस बारे में "
        "यही एक संदेश है।"
    ),
}


async def alert_low_stock(wf: WorkflowContext) -> None:
    """Alert the owner about items at or below their reorder level.

    Each low-stock episode is alerted once: the KV key ``low:<sku>`` is set when an
    alert goes out and cleared when the item is above its reorder level again.
    """
    ctx = wf.tool_ctx
    fresh: list[str] = []
    for row in await ctx.connectors.sheets.read_rows(STOCK):
        sku = row.values.get("sku", "")
        qty = int(row.values.get("qty") or 0)
        level = int(row.values.get("reorder_level") or 0)
        key = f"low:{sku}"
        if qty <= level:
            if not ctx.kv.get(key):
                fresh.append(sku)
        elif ctx.kv.get(key):
            ctx.kv.delete(key)
    if not fresh:
        return None
    outcome = await wf.call_tool("notify_owner_low_stock", {"skus": fresh})
    if outcome.status == "ok":
        for sku in fresh:
            ctx.kv.set(f"low:{sku}", ctx.now_local().date().isoformat())
    return None


async def notify_back_in_stock(wf: WorkflowContext) -> None:
    """Restock an item and propose one message to each customer waiting for it."""
    ctx = wf.tool_ctx
    sku = str(wf.event.raw.get("sku", "")).strip()
    try:
        qty = int(wf.event.raw.get("qty", 0))
    except (TypeError, ValueError):
        return None
    restocked = await wf.call_tool("restock_shop_item", {"sku": sku, "qty": qty})
    if restocked.status != "ok" or qty <= 0:
        return None
    item = restocked.output
    waiting = await ctx.connectors.sheets.find_rows(WAITLIST, sku=sku, status="waiting")
    for row in waiting:
        entry = row.values
        phone = entry.get("phone", "")
        if not phone.startswith("+"):
            continue
        contact = Contact(phone=phone, name=entry.get("name") or None)
        record = ctx.db.contacts.by_key(contact.key)
        if record is not None and record.opted_out:
            await wf.call_tool(
                "close_stock_waitlist_entry", {"sku": sku, "phone": phone, "status": "opted_out"}
            )
            continue
        key = f"back_in_stock:{sku}:{phone}:{entry.get('consent_at', '')}"
        if ctx.kv.get(key):
            continue
        channel = entry.get("channel") or ctx.profile.owner_channel
        lang = contact_language(ctx, contact, stored=entry.get("language"), channel=channel)
        text = BACK_IN_STOCK_TEXT[lang].format(
            name=(entry.get("name") or "").split(" ")[0] or "there",
            item=item["item"],
            business=ctx.profile.name,
            price=item["price_inr"],
            unit=item["unit"],
        )
        outcome = await wf.call_tool(
            "send_message",
            {"phone": phone, "name": entry.get("name") or None, "text": text, "channel": channel},
        )
        await wf.call_tool(
            "close_stock_waitlist_entry", {"sku": sku, "phone": phone, "status": "offered"}
        )
        ctx.kv.set(
            key, {"status": outcome.status, "approval_id": outcome.approval_id, "language": lang}
        )
    return None


async def seed_sheets(
    registry: ConnectorRegistry, data_dir: Path, tabs: tuple[tuple[str, list[str]], ...]
) -> None:
    """Make sure every tab this pack uses exists, seeded from ``data/<tab>.csv``.

    Registers an in-memory store if no sheets store exists. If another pack already
    registered an in-memory store, the missing tabs are added to it. A real (non in-memory)
    store is left alone: its tabs are managed by the owner.
    """
    if registry.has_store("sheets"):
        store = registry.store("sheets")
        if not isinstance(store, InMemorySheetsStore):
            return
    else:
        store = InMemorySheetsStore()
        registry.register_store("sheets", store)
    for sheet, headers in tabs:
        try:
            await store.headers(sheet)
            continue
        except KeyError:
            pass
        csv_path = data_dir / f"{sheet}.csv"
        if csv_path.exists():
            store.load_csv(sheet, csv_path)
        else:
            store.create_sheet(sheet, headers)


async def setup(registry: ConnectorRegistry, data_dir: Path) -> None:
    """Register in-memory stores (seeded from ``data/*.csv``) unless real ones exist."""
    await seed_sheets(
        registry,
        data_dir,
        ((STOCK, STOCK_HEADERS), (ORDERS, ORDER_HEADERS), (WAITLIST, WAITLIST_HEADERS)),
    )


PACK = Pack(
    name="retail",
    title="Neighbourhood store counter",
    description="Order status, prices and stock, owner-approved refunds, low-stock alerts "
    "and consented back-in-stock messages for a small shop.",
    persona=PERSONA,
    tools=TOOLS,
    workflows=(
        Workflow(
            name="orders",
            description="Order status, prices, availability and back-in-stock sign-ups",
            trigger=on_message(
                keywords=[
                    "order",
                    "orders",
                    "status",
                    "delivery",
                    "deliver",
                    "delivered",
                    "price",
                    "rate",
                    "available",
                    "stock",
                    "kab",
                    "aayega",
                    "aaega",
                    "pahuncha",
                    "kitne",
                    "kitna",
                    "kitne ka",
                    "milega",
                    "hai kya",
                    "notify",
                ],
                intents=["retail_order_status", "price_availability"],
                default=True,
            ),
            tools=(
                "check_shop_items",
                "retail_order_status",
                "list_my_retail_orders",
                "notify_when_back_in_stock",
                "escalate_to_owner",
            ),
            instructions=ORDERS_INSTRUCTIONS,
        ),
        Workflow(
            name="returns",
            description="Return and refund requests (the owner approves every refund)",
            trigger=on_message(
                keywords=[
                    "return",
                    "refund",
                    "exchange",
                    "replace",
                    "replacement",
                    "damaged",
                    "spoiled",
                    "expired",
                    "broken",
                    "leak",
                    "leaking",
                    "wapas",
                    "vapas",
                    "kharab",
                    "toota",
                    "tuta",
                    "paise wapas",
                ],
                intents=["return_refund"],
                priority=10,
            ),
            tools=(
                "list_my_retail_orders",
                "retail_return_eligibility",
                "request_retail_refund",
                "escalate_to_owner",
            ),
            instructions=RETURNS_INSTRUCTIONS,
            resume_after_approval=True,
        ),
        Workflow(
            name="low_stock",
            description="09:00 daily low-stock alert to the owner",
            trigger=on_schedule("0 9 * * *"),
            tools=("notify_owner_low_stock",),
            handler=alert_low_stock,
        ),
        Workflow(
            name="back_in_stock",
            description="When an item is restocked, message the customers who asked for it "
            "(owner approves each message)",
            trigger=on_event("stock.restocked"),
            tools=("restock_shop_item", "send_message", "close_stock_waitlist_entry"),
            handler=notify_back_in_stock,
        ),
    ),
    root=ROOT,
    setup=setup,
    required_stores=("sheets",),
    languages=("en", "hi", "hinglish"),
    tags=("retail", "kirana", "orders"),
)
