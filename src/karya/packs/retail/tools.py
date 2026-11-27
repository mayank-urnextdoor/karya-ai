"""Retail tools: stock lookup, order status, returns/refunds, restock and waitlist.

Stores used: ``sheets`` with tabs ``stock``, ``orders`` and ``waitlist``.

Profile keys read:

* ``policies.return_window_days`` - days after delivery a return can be requested (default 2)
* ``policies.refund_timeline`` - text told to the customer once a refund is approved

Security, enforced here rather than in the prompt:

* a customer only ever sees or acts on **their own** orders (the order's ``phone``
  must equal the number they are messaging from). An order that does not exist and an
  order that belongs to someone else produce the same error;
* ``request_retail_refund`` is ``money`` risk, so it always waits for the owner, and it
  re-checks ownership, eligibility and the amount when the owner approves (an edited
  amount above what was paid is refused);
* stock quantities are never shown to customers, only in-stock yes/no;
* back-in-stock messages go only to people who asked for that item (the waitlist row
  records when they asked) and who have not opted out.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from karya.compliance import normalize
from karya.connectors.stores import Row
from karya.events import Contact
from karya.packs.retail.language import contact_language, remember_language
from karya.tools import AnyTool, ToolContext, ToolError, tool

STOCK = "stock"
ORDERS = "orders"
WAITLIST = "waitlist"
STOCK_HEADERS = [
    "sku",
    "item",
    "aliases",
    "category",
    "unit",
    "price_inr",
    "qty",
    "reorder_level",
]
ORDER_HEADERS = [
    "order_id",
    "phone",
    "customer_name",
    "items",
    "total_inr",
    "payment",
    "status",
    "eta",
    "placed_at",
    "delivered_at",
    "refund_status",
    "refund_amount_inr",
    "refund_reason",
]
WAITLIST_HEADERS = ["sku", "phone", "name", "language", "channel", "consent_at", "status"]
RETURNABLE_STATUSES = ("delivered",)


def _int(value: str | None) -> int:
    try:
        return int(str(value or "").replace(",", "").strip())
    except ValueError:
        return 0


def _stamp(ctx: ToolContext) -> str:
    return ctx.now_local().isoformat(timespec="minutes")


def _contact_id(contact: Contact) -> str:
    return contact.phone or (contact.email or "").lower()


def item_view(row: dict[str, str]) -> dict[str, object]:
    return {
        "sku": row.get("sku", ""),
        "item": row.get("item", ""),
        "unit": row.get("unit", ""),
        "price_inr": _int(row.get("price_inr")),
        "in_stock": _int(row.get("qty")) > 0,
    }


def match_stock(rows: list[Row], query: str) -> list[dict[str, str]]:
    """Stock rows whose name or local-language alias matches ``query``."""
    wanted = normalize(query)
    if not wanted:
        return []
    exact: list[dict[str, str]] = []
    partial: list[dict[str, str]] = []
    for row in rows:
        names = [row.values.get("item", ""), *row.values.get("aliases", "").split("|")]
        normalized = [normalize(n) for n in names if n.strip()]
        if wanted in normalized:
            exact.append(row.values)
        elif any(f" {n} " in f" {wanted} " or f" {wanted} " in f" {n} " for n in normalized):
            partial.append(row.values)
    return exact or partial


async def _stock_row(ctx: ToolContext, sku: str) -> Row:
    rows = await ctx.connectors.sheets.find_rows(STOCK, sku=sku.strip())
    if not rows:
        raise ToolError(f"no item with sku {sku}; call check_shop_items to find it")
    return rows[0]


async def _owned_order(ctx: ToolContext, order_id: str) -> Row:
    contact = ctx.require_contact()
    rows = await ctx.connectors.sheets.find_rows(ORDERS, order_id=order_id.strip())
    # Same error for "missing" and "not yours", so other customers' order ids can't be probed.
    if not rows or rows[0].values.get("phone", "") != _contact_id(contact):
        raise ToolError(f"no order {order_id} for this phone number")
    return rows[0]


def _order_view(row: dict[str, str]) -> dict[str, object]:
    view: dict[str, object] = {
        "order_id": row.get("order_id", ""),
        "items": row.get("items", ""),
        "total_inr": _int(row.get("total_inr")),
        "payment": row.get("payment", ""),
        "status": row.get("status", ""),
        "placed_at": row.get("placed_at", ""),
    }
    for key in ("eta", "delivered_at", "refund_status"):
        if row.get(key):
            view[key] = row[key]
    if row.get("refund_amount_inr"):
        view["refund_amount_inr"] = _int(row.get("refund_amount_inr"))
    return view


def _eligibility(ctx: ToolContext, order: dict[str, str]) -> tuple[bool, str, int]:
    """(eligible, reason, max refund in Rs) for a return on ``order``."""
    total = _int(order.get("total_inr"))
    if order.get("refund_status"):
        return False, f"a refund is already {order['refund_status']} for this order", 0
    if order.get("status") not in RETURNABLE_STATUSES:
        return False, f"the order is {order.get('status') or 'not delivered'} yet", 0
    window = int(ctx.profile.policies.get("return_window_days", 2))
    try:
        delivered = datetime.fromisoformat(order.get("delivered_at", ""))
    except ValueError:
        return False, "no delivery time recorded; the owner must check", 0
    if delivered.tzinfo is None:
        delivered = delivered.replace(tzinfo=ctx.profile.tz)
    if ctx.clock.now() - delivered > timedelta(days=window):
        return False, f"returns are accepted within {window} days of delivery", 0
    return True, "within the return window", total


# ---------------------------------------------------------------------- shop tools
class ItemsQuery(BaseModel):
    items: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Items as the customer wrote them, e.g. ['atta', 'sarson tel']",
    )


@tool(risk="read")
async def check_shop_items(ctx: ToolContext, args: ItemsQuery) -> list[dict[str, object]]:
    """Look up price and availability of items in the stock sheet (names or local
    aliases). Quote only these prices."""
    remember_language(ctx)
    rows = await ctx.connectors.sheets.read_rows(STOCK)
    results: list[dict[str, object]] = []
    for query in args.items:
        found = match_stock(rows, query)
        results.append(
            {"query": query, "matches": [item_view(v) for v in found[:3]], "found": bool(found)}
        )
    return results


class OrderRef(BaseModel):
    order_id: str = Field(description="Order id as given by the customer, e.g. ORD-1042")


@tool(risk="read")
async def retail_order_status(ctx: ToolContext, args: OrderRef) -> dict[str, object]:
    """Status of one of the customer's own orders."""
    remember_language(ctx)
    return _order_view((await _owned_order(ctx, args.order_id)).values)


class NoInput(BaseModel):
    pass


@tool(risk="read")
async def list_my_retail_orders(ctx: ToolContext, args: NoInput) -> list[dict[str, object]]:
    """The customer's five most recent orders (newest first)."""
    contact = ctx.require_contact()
    remember_language(ctx)
    rows = await ctx.connectors.sheets.find_rows(ORDERS, phone=_contact_id(contact))
    ordered = sorted(rows, key=lambda r: r.values.get("placed_at", ""), reverse=True)
    return [_order_view(r.values) for r in ordered[:5]]


class WaitlistInput(BaseModel):
    sku: str = Field(description="sku from check_shop_items of an item that is out of stock")


@tool(risk="write", summary=lambda a: f"Add customer to the back-in-stock list for {a.sku}")
async def notify_when_back_in_stock(ctx: ToolContext, args: WaitlistInput) -> dict[str, object]:
    """Put the customer on the back-in-stock list for one out-of-stock item. Use only when
    the customer asked to be told; that request is their consent for one message."""
    contact = ctx.require_contact()
    detected = remember_language(ctx)
    stock = (await _stock_row(ctx, args.sku)).values
    if _int(stock.get("qty")) > 0:
        raise ToolError(f"{stock['item']} is in stock now; no need to wait")
    sheets = ctx.connectors.sheets
    phone = _contact_id(contact)
    existing = await sheets.find_rows(WAITLIST, sku=stock["sku"], phone=phone, status="waiting")
    if existing:
        return {"item": stock["item"], "status": "already_waiting"}
    language = detected or contact_language(ctx, contact, channel=ctx.channel)
    await sheets.append_row(
        WAITLIST,
        {
            "sku": stock["sku"],
            "phone": phone,
            "name": contact.name or "",
            "language": language,
            "channel": ctx.channel or "",
            "consent_at": _stamp(ctx),
            "status": "waiting",
        },
    )
    return {"item": stock["item"], "status": "waiting", "language": language}


# -------------------------------------------------------------------- return tools
@tool(risk="read")
async def retail_return_eligibility(ctx: ToolContext, args: OrderRef) -> dict[str, object]:
    """Whether one of the customer's own orders can still be returned/refunded, and the
    most that can be refunded. Call before request_retail_refund."""
    remember_language(ctx)
    order = (await _owned_order(ctx, args.order_id)).values
    eligible, reason, max_refund = _eligibility(ctx, order)
    return {
        "order_id": order["order_id"],
        "items": order.get("items", ""),
        "eligible": eligible,
        "reason": reason,
        "max_refund_inr": max_refund,
        "returns_policy": ctx.profile.policies.get("returns", ""),
    }


class RefundInput(BaseModel):
    order_id: str
    amount_inr: int = Field(gt=0, description="Refund amount in rupees for the affected items")
    reason: str = Field(min_length=3, max_length=200, description="What went wrong, briefly")


@tool(
    risk="money",
    summary=lambda a: f"REFUND Rs {a.amount_inr} on {a.order_id}: {a.reason}",
)
async def request_retail_refund(ctx: ToolContext, args: RefundInput) -> dict[str, object]:
    """Record a refund for one of the customer's own orders. Always needs the owner's
    approval; nothing is refunded until then."""
    row = await _owned_order(ctx, args.order_id)
    eligible, reason, max_refund = _eligibility(ctx, row.values)
    if not eligible:
        raise ToolError(f"order {args.order_id} cannot be refunded: {reason}")
    if args.amount_inr > max_refund:
        raise ToolError(f"refund cannot exceed the order total of Rs {max_refund}")
    await ctx.connectors.sheets.update_row(
        ORDERS,
        row.index,
        {
            "refund_status": "approved",
            "refund_amount_inr": str(args.amount_inr),
            "refund_reason": args.reason,
        },
    )
    return {
        "order_id": args.order_id,
        "refund_inr": args.amount_inr,
        "status": "approved",
        "timeline": ctx.profile.policies.get("refund_timeline", ""),
    }


# -------------------------------------------------------- internal (handlers only)
class LowStockInput(BaseModel):
    skus: list[str] = Field(min_length=1, max_length=50)


@tool(risk="write", summary=lambda a: f"Low-stock alert to owner: {', '.join(a.skus)}")
async def notify_owner_low_stock(ctx: ToolContext, args: LowStockInput) -> dict[str, object]:
    """Tell the owner which items are at or below their reorder level (owner only)."""
    lines = []
    for sku in args.skus:
        stock = (await _stock_row(ctx, sku)).values
        lines.append(
            f"- {stock['item']} ({stock['sku']}): {stock.get('qty') or 0} left, "
            f"reorder level {stock.get('reorder_level') or 0}"
        )
    text = "Low stock today:\n" + "\n".join(lines)
    outcome = await ctx.outbound.notify_owner(text)
    if outcome is None or outcome.status != "sent":
        raise ToolError("could not reach the owner")
    return {"alerted": args.skus}


class RestockInput(BaseModel):
    sku: str
    qty: int = Field(ge=0, le=100_000, description="New quantity on the shelf")


@tool(risk="write", summary=lambda a: f"Set stock of {a.sku} to {a.qty}")
async def restock_shop_item(ctx: ToolContext, args: RestockInput) -> dict[str, object]:
    """Update an item's quantity after a delivery from the supplier."""
    row = await _stock_row(ctx, args.sku)
    updated = await ctx.connectors.sheets.update_row(STOCK, row.index, {"qty": str(args.qty)})
    return {**item_view(updated.values), "qty": args.qty}


class WaitlistUpdate(BaseModel):
    sku: str
    phone: str
    status: str = Field(pattern=r"^(offered|opted_out)$")


@tool(risk="write")
async def close_stock_waitlist_entry(ctx: ToolContext, args: WaitlistUpdate) -> dict[str, object]:
    """Mark a back-in-stock waitlist entry as handled (used by the restock job only)."""
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(WAITLIST, sku=args.sku, phone=args.phone, status="waiting")
    for row in rows:
        await sheets.update_row(WAITLIST, row.index, {"status": args.status})
    return {"updated": len(rows)}


TOOLS: tuple[AnyTool, ...] = (
    check_shop_items,
    retail_order_status,
    list_my_retail_orders,
    notify_when_back_in_stock,
    retail_return_eligibility,
    request_retail_refund,
    notify_owner_low_stock,
    restock_shop_item,
    close_stock_waitlist_entry,
)
