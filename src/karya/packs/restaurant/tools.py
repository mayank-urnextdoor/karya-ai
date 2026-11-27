"""Restaurant tools: table reservations, menu, takeaway orders, review replies, stock.

Stores used
-----------
``calendar`` (:class:`CalendarStore`): one event per reservation, ``metadata.kind ==
"reservation"`` and ``metadata.party_size``. Capacity is counted in covers (seats), so one
calendar serves the whole dining room.

``sheets`` (:class:`SheetsStore`) tabs:

* ``takeaway_orders`` - takeaway orders (``ORDER_HEADERS``); not ``orders``, which is
  the retail pack's tab with different columns
* ``reviews``   - guest reviews and the owner-approved replies (``REVIEW_HEADERS``)
* ``inventory`` - ``item, unit, on_hand, reorder_level, supplier``

Profile keys read
-----------------
``services.menu``                  list of ``{name, price_inr, veg, category, allergens,
                                   available}``; ``allergens`` is copied verbatim from the
                                   owner's menu and never inferred
``services.reservations``          ``table_minutes`` (90), ``capacity_covers`` (40),
                                   ``max_party_auto`` (8), ``max_party_size`` (30),
                                   ``slot_step_minutes`` (30), ``min_notice_minutes`` (60)
``services.takeaway``              ``min_prep_minutes`` (30), ``packing_charge_inr`` (0),
                                   ``max_items`` (25), ``max_discount_pct`` (10)
``policies.allergens``             shown with every menu lookup

Security: customers can only see or change their own reservations and orders (matched
on the phone/email they are messaging from). "Not yours" and "missing" return the same
error so ids cannot be probed. Prices and totals always come from the profile menu,
never from the model.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from karya.connectors.stores import CalendarEvent, CalendarEventUpdate, NewCalendarEvent, Row
from karya.events import Contact
from karya.language import Lang, by_language, detect_language, language_for
from karya.tools import AnyTool, ToolContext, ToolError, next_sequential_id, tool

ORDERS = "takeaway_orders"
REVIEWS = "reviews"
INVENTORY = "inventory"
ORDER_HEADERS = [
    "order_id",
    "created_at",
    "phone",
    "customer_name",
    "items",
    "subtotal_inr",
    "packing_inr",
    "discount_inr",
    "total_inr",
    "pickup_time",
    "status",
    "language",
    "notes",
]
REVIEW_HEADERS = [
    "review_id",
    "received_at",
    "source",
    "author",
    "phone",
    "rating",
    "text",
    "reply",
    "reply_status",
]
INVENTORY_HEADERS = ["item", "unit", "on_hand", "reorder_level", "supplier"]
MAX_UPCOMING_RESERVATIONS = 3
MAX_OPEN_ORDERS = 3
OPEN_ORDER_STATUSES = ("awaiting_confirmation", "confirmed")


# --------------------------------------------------------------------------- helpers
def _settings(ctx: ToolContext, key: str) -> dict[str, Any]:
    value = ctx.profile.services.get(key, {})
    return value if isinstance(value, dict) else {}


def _res(ctx: ToolContext, key: str, default: int) -> int:
    return int(_settings(ctx, "reservations").get(key, default))


def _takeaway(ctx: ToolContext, key: str, default: int) -> int:
    return int(_settings(ctx, "takeaway").get(key, default))


def _table_time(ctx: ToolContext) -> timedelta:
    return timedelta(minutes=_res(ctx, "table_minutes", 90))


def _localize(ctx: ToolContext, value: datetime) -> datetime:
    """Interpret naive datetimes from the model as business-local time."""
    return value.replace(tzinfo=ctx.profile.tz) if value.tzinfo is None else value


def _same_person(contact: Contact, phone: str | None, email: str | None = None) -> bool:
    if contact.phone and phone and contact.phone == phone:
        return True
    return bool(contact.email and email and contact.email.lower() == email.lower())


def _clock(value: datetime) -> str:
    return f"{value.hour % 12 or 12}:{value:%M} {value:%p}"


def _menu(ctx: ToolContext) -> list[dict[str, Any]]:
    menu = ctx.profile.services.get("menu", [])
    return [m for m in menu if isinstance(m, dict) and m.get("name")] if menu else []


def _menu_item(ctx: ToolContext, name: str) -> dict[str, Any]:
    wanted = " ".join(name.lower().split())
    for item in _menu(ctx):
        if " ".join(str(item["name"]).lower().split()) == wanted:
            if item.get("available", True) is False:
                raise ToolError(f"{item['name']} is not available today")
            return item
    raise ToolError(f"{name!r} is not on the menu; call menu_lookup and use exact item names")


def _is_reservation(event: CalendarEvent) -> bool:
    return event.metadata.get("kind") == "reservation"


def _covers(event: CalendarEvent) -> int:
    return int(event.metadata.get("party_size", 0) or 0)


async def _covers_used(
    ctx: ToolContext, start: datetime, end: datetime, ignore_id: str | None = None
) -> int:
    events = await ctx.connectors.calendar.list_events(start, end)
    return sum(_covers(e) for e in events if _is_reservation(e) and e.id != ignore_id)


def _fits_opening_hours(ctx: ToolContext, start: datetime) -> bool:
    local = ctx.profile.local(start)
    end = (local + _table_time(ctx)).time()
    return any(
        w.start <= local.time() and end <= w.end and local.time() < end
        for w in ctx.profile.windows_on(local.date())
    )


async def _check_table(ctx: ToolContext, start: datetime, party_size: int) -> None:
    notice = timedelta(minutes=_res(ctx, "min_notice_minutes", 60))
    if start < ctx.clock.now() + notice:
        raise ToolError("that time is in the past or too soon; pick a later time")
    local = ctx.profile.local(start)
    if not _fits_opening_hours(ctx, start):
        raise ToolError(f"we cannot seat a table at {local:%a %d %b %H:%M} (outside service)")
    capacity = _res(ctx, "capacity_covers", 40)
    used = await _covers_used(ctx, start, start + _table_time(ctx))
    if used + party_size > capacity:
        raise ToolError("not enough seats free at that time; call find_tables for options")


def _reservation_view(ctx: ToolContext, event: CalendarEvent) -> dict[str, object]:
    start = ctx.profile.local(event.start)
    return {
        "reservation_id": event.id,
        "guest_name": event.attendee_name or "",
        "party_size": _covers(event),
        "date": f"{start:%Y-%m-%d}",
        "day": f"{start:%A}",
        "time": f"{start:%H:%M}",
        "status": event.status,
    }


async def _create_reservation(
    ctx: ToolContext, start: datetime, party_size: int, guest_name: str, note: str, large: bool
) -> dict[str, object]:
    contact = ctx.require_contact()
    await _check_table(ctx, start, party_size)
    now = ctx.clock.now()
    upcoming = [
        e
        for e in await ctx.connectors.calendar.list_events(now, now + timedelta(days=90))
        if _is_reservation(e) and _same_person(contact, e.attendee_phone, e.attendee_email)
    ]
    if len(upcoming) >= MAX_UPCOMING_RESERVATIONS:
        raise ToolError("this number already has the maximum number of upcoming reservations")
    event = await ctx.connectors.calendar.create_event(
        NewCalendarEvent(
            title=f"Table for {party_size}: {guest_name}",
            start=start,
            end=start + _table_time(ctx),
            description=note,
            attendee_name=guest_name,
            attendee_phone=contact.phone,
            attendee_email=contact.email,
            metadata={
                "kind": "reservation",
                "party_size": party_size,
                "large_party": large,
                "channel": ctx.channel or "",
                "thread_id": ctx.thread_id or "",
            },
        )
    )
    return _reservation_view(ctx, event)


async def _owned_reservation(ctx: ToolContext, reservation_id: str) -> CalendarEvent:
    contact = ctx.require_contact()
    event = await ctx.connectors.calendar.get_event(reservation_id)
    # Same error for "missing" and "not yours" so other guests' ids cannot be probed.
    if (
        event is None
        or not _is_reservation(event)
        or not _same_person(contact, event.attendee_phone, event.attendee_email)
        or event.status != "confirmed"
    ):
        raise ToolError(f"no active reservation {reservation_id} for this customer")
    return event


async def _owned_order(ctx: ToolContext, order_id: str) -> Row:
    contact = ctx.require_contact()
    rows = await ctx.connectors.sheets.find_rows(ORDERS, order_id=order_id)
    # Only this customer's rows; a duplicated id (e.g. a row added by hand) is refused
    # rather than guessed, and "missing" and "not yours" give the same error.
    owned = [r for r in rows if _same_person(contact, r.values.get("phone"))]
    if len(owned) != 1:
        raise ToolError(f"no order {order_id} for this customer")
    return owned[0]


def _order_view(row: Row) -> dict[str, object]:
    v = row.values
    return {
        "order_id": v["order_id"],
        "items": v["items"],
        "total_inr": int(v.get("total_inr") or 0),
        "pickup_time": v["pickup_time"],
        "status": v["status"],
    }


# ----------------------------------------------------------------------- reservations
class FindTablesInput(BaseModel):
    day: date = Field(description="Local date, YYYY-MM-DD")
    party_size: int = Field(ge=1, le=100, description="Number of guests")
    part_of_day: Literal["any", "lunch", "dinner"] = "any"


@tool(risk="read")
async def find_tables(ctx: ToolContext, args: FindTablesInput) -> dict[str, object]:
    """List reservation times (local HH:MM) with enough free seats for the party."""
    windows = ctx.profile.windows_on(args.day)
    if not windows:
        return {"day": args.day.isoformat(), "open": False, "times": []}
    step = timedelta(minutes=_res(ctx, "slot_step_minutes", 30))
    notice = ctx.clock.now() + timedelta(minutes=_res(ctx, "min_notice_minutes", 60))
    capacity = _res(ctx, "capacity_covers", 40)
    times: list[str] = []
    for window in windows:
        cursor = datetime.combine(args.day, window.start, tzinfo=ctx.profile.tz)
        while _fits_opening_hours(ctx, cursor):
            meal = "lunch" if cursor.hour < 17 else "dinner"
            if cursor >= notice and args.part_of_day in ("any", meal):
                used = await _covers_used(ctx, cursor, cursor + _table_time(ctx))
                if used + args.party_size <= capacity:
                    times.append(f"{cursor:%H:%M}")
            cursor += step
    return {
        "day": args.day.isoformat(),
        "weekday": f"{args.day:%A}",
        "open": True,
        "times": times[:10],
        "table_minutes": int(_table_time(ctx).total_seconds() // 60),
        "needs_owner_approval": args.party_size > _res(ctx, "max_party_auto", 8),
    }


class ReserveInput(BaseModel):
    start: datetime = Field(description="Local start time, e.g. 2026-12-12T20:00")
    party_size: int = Field(ge=1, le=100)
    guest_name: str = Field(min_length=2, max_length=80)
    note: str = Field(default="", max_length=200, description="e.g. 'window seat', 'birthday'")


@tool(risk="write", summary=lambda a: f"Table for {a.party_size} at {a.start:%Y-%m-%d %H:%M}")
async def reserve_table(ctx: ToolContext, args: ReserveInput) -> dict[str, object]:
    """Reserve a table for the customer in this conversation (regular party sizes)."""
    limit = _res(ctx, "max_party_auto", 8)
    if args.party_size > limit:
        raise ToolError(
            f"parties above {limit} need the owner's OK; call request_large_party_booking"
        )
    start = _localize(ctx, args.start)
    return await _create_reservation(
        ctx, start, args.party_size, args.guest_name, args.note, large=False
    )


class LargePartyInput(ReserveInput):
    occasion: str = Field(default="", max_length=120, description="e.g. birthday, office lunch")


@tool(
    risk="write",
    summary=lambda a: (
        f"LARGE PARTY: {a.party_size} guests for {a.guest_name} at "
        f"{a.start:%a %d %b %H:%M} ({a.occasion or 'no occasion given'})"
    ),
)
async def request_large_party_booking(ctx: ToolContext, args: LargePartyInput) -> dict[str, object]:
    """Book a table for a large party or private event. Always waits for the owner."""
    hard_limit = _res(ctx, "max_party_size", 30)
    if args.party_size > hard_limit:
        raise ToolError(f"we can seat at most {hard_limit}; offer to have the manager call")
    start = _localize(ctx, args.start)
    note = "; ".join(x for x in (args.occasion, args.note) if x)
    return await _create_reservation(ctx, start, args.party_size, args.guest_name, note, True)


class NoInput(BaseModel):
    pass


@tool(risk="read")
async def list_my_reservations(ctx: ToolContext, args: NoInput) -> list[dict[str, object]]:
    """List the customer's upcoming reservations."""
    contact = ctx.require_contact()
    now = ctx.clock.now()
    events = await ctx.connectors.calendar.list_events(now, now + timedelta(days=90))
    return [
        _reservation_view(ctx, e)
        for e in events
        if _is_reservation(e)
        and e.status == "confirmed"
        and _same_person(contact, e.attendee_phone, e.attendee_email)
    ]


class ReservationRef(BaseModel):
    reservation_id: str


@tool(risk="write", summary=lambda a: f"Cancel reservation {a.reservation_id}")
async def cancel_reservation(ctx: ToolContext, args: ReservationRef) -> dict[str, object]:
    """Cancel one of the customer's reservations."""
    event = await _owned_reservation(ctx, args.reservation_id)
    updated = await ctx.connectors.calendar.update_event(
        event.id, CalendarEventUpdate(status="cancelled")
    )
    return _reservation_view(ctx, updated)


# ------------------------------------------------------------------------------- menu
class MenuQuery(BaseModel):
    query: str = Field(default="", max_length=80, description="Dish or category; empty = all")
    veg_only: bool = False


@tool(risk="read")
async def menu_lookup(ctx: ToolContext, args: MenuQuery) -> dict[str, object]:
    """Look up dishes, prices, veg/non-veg and the allergens the owner listed."""
    words = args.query.lower().split()
    items = []
    for item in _menu(ctx):
        haystack = f"{item['name']} {item.get('category', '')}".lower()
        if words and not all(w in haystack for w in words):
            continue
        if args.veg_only and not item.get("veg", False):
            continue
        items.append(
            {
                "name": item["name"],
                "price_inr": int(item.get("price_inr", 0)),
                "veg": bool(item.get("veg", False)),
                "category": item.get("category", ""),
                "allergens_listed_by_owner": list(item.get("allergens", [])),
                "available": item.get("available", True) is not False,
            }
        )
    return {
        "items": items[:15],
        "more": len(items) > 15,
        "allergen_policy": ctx.profile.policies.get(
            "allergens", "Ask the restaurant about allergens; nothing is guaranteed allergen-free."
        ),
        "guarantee": "none: allergen lists are the owner's notes, not a safety guarantee",
    }


# ---------------------------------------------------------------------------- orders
class OrderLine(BaseModel):
    item: str = Field(description="Exact menu item name from menu_lookup")
    qty: int = Field(ge=1, le=20)


class PlaceOrderInput(BaseModel):
    lines: list[OrderLine] = Field(min_length=1, max_length=15)
    pickup_time: datetime = Field(description="Local pickup time, e.g. 2026-12-11T13:30")
    customer_name: str = Field(min_length=2, max_length=80)
    notes: str = Field(default="", max_length=200, description="e.g. 'less spicy'")


@tool(
    risk="write",
    summary=lambda a: (
        f"Takeaway for {a.customer_name} at {a.pickup_time:%H:%M}: "
        + ", ".join(f"{line.qty} x {line.item}" for line in a.lines)
    ),
)
async def place_takeaway_order(ctx: ToolContext, args: PlaceOrderInput) -> dict[str, object]:
    """Record a takeaway order (status awaiting_confirmation). Prices come from the menu.
    Then call confirm_takeaway_order so the restaurant confirms it with the customer."""
    contact = ctx.require_contact()
    if not contact.phone:
        raise ToolError("takeaway orders need a phone number")
    lines: list[str] = []
    subtotal = 0
    count = 0
    for line in args.lines:
        item = _menu_item(ctx, line.item)
        price = int(item.get("price_inr", 0))
        subtotal += price * line.qty
        count += line.qty
        lines.append(f"{line.qty} x {item['name']} (Rs {price})")
    if count > _takeaway(ctx, "max_items", 25):
        raise ToolError("that is a large order; ask the customer to call the restaurant")
    pickup = _localize(ctx, args.pickup_time)
    prep = timedelta(minutes=_takeaway(ctx, "min_prep_minutes", 30))
    if pickup < ctx.clock.now() + prep:
        raise ToolError(f"pickup needs at least {int(prep.total_seconds() // 60)} minutes")
    local = ctx.profile.local(pickup)
    if not ctx.profile.is_open(pickup):
        raise ToolError(f"the kitchen is closed at {local:%a %d %b %H:%M}")
    sheets = ctx.connectors.sheets
    open_orders = [
        r
        for r in await sheets.find_rows(ORDERS, phone=contact.phone)
        if r.values.get("status") in OPEN_ORDER_STATUSES
    ]
    if len(open_orders) >= MAX_OPEN_ORDERS:
        raise ToolError("this number already has several open orders; ask them to call us")
    packing = _takeaway(ctx, "packing_charge_inr", 0)
    order_id = next_sequential_id(
        ctx, await sheets.read_rows(ORDERS), column="order_id", prefix="ord_"
    )
    text = ctx.event.text if ctx.event is not None else ""
    await sheets.append_row(
        ORDERS,
        {
            "order_id": order_id,
            "created_at": ctx.profile.local(ctx.clock.now()).isoformat(timespec="minutes"),
            "phone": contact.phone,
            "customer_name": args.customer_name,
            "items": "; ".join(lines),
            "subtotal_inr": str(subtotal),
            "packing_inr": str(packing),
            "discount_inr": "0",
            "total_inr": str(subtotal + packing),
            "pickup_time": local.isoformat(timespec="minutes"),
            "status": "awaiting_confirmation",
            "language": detect_language(text) or "",
            "notes": args.notes,
        },
    )
    return {
        "order_id": order_id,
        "items": lines,
        "subtotal_inr": subtotal,
        "packing_inr": packing,
        "total_inr": subtotal + packing,
        "pickup": f"{local:%a %d %b %H:%M}",
        "status": "awaiting_confirmation",
    }


class OrderRef(BaseModel):
    order_id: str


def _confirmation_text(ctx: ToolContext, v: dict[str, str], lang: Lang) -> str:
    pickup = datetime.fromisoformat(v["pickup_time"])
    when = f"{pickup:%a %d %b}, {_clock(pickup)}"
    first = (v.get("customer_name") or "").split(" ")[0]
    total = v.get("total_inr", "0")
    items = v.get("items", "")
    return by_language(
        lang,
        en=(
            f"Hi {first}, your takeaway order {v['order_id']} at {ctx.profile.name} is "
            f"confirmed: {items}. Total Rs {total}, pay at pickup. Pickup: {when}."
        ),
        hi=(
            f"नमस्ते {first} जी, {ctx.profile.name} पर आपका टेकअवे ऑर्डर {v['order_id']} "
            f"कन्फ़र्म है: {items}. कुल Rs {total}, भुगतान पिकअप पर. पिकअप: {when}."
        ),
        hinglish=(
            f"Hi {first} ji, {ctx.profile.name} pe aapka takeaway order {v['order_id']} "
            f"confirm ho gaya hai: {items}. Total Rs {total}, payment pickup pe. Pickup: {when}."
        ),
    )


@tool(
    risk="send",
    summary=lambda a: f"Confirm takeaway order {a.order_id} and send the customer the summary",
)
async def confirm_takeaway_order(ctx: ToolContext, args: OrderRef) -> dict[str, object]:
    """Confirm the customer's order with the kitchen and send them the confirmation.
    Needs the owner's approval; the confirmation text is generated from the order row."""
    contact = ctx.require_contact()
    row = await _owned_order(ctx, args.order_id)
    if row.values.get("status") != "awaiting_confirmation":
        raise ToolError(f"order {args.order_id} is {row.values.get('status')}, not awaiting")
    lang = language_for(ctx, contact, hint=row.values.get("language"))
    text = _confirmation_text(ctx, row.values, lang)
    outcome = await ctx.outbound.send(
        contact,
        text,
        channel=ctx.channel or "whatsapp",
        proactive="auto",  # sent when the owner approves, which may be much later
        thread_id=ctx.thread_id,
        run_id=ctx.run_id,
        workflow=ctx.workflow,
        message_type="order_update",
    )
    if outcome.status in ("blocked", "failed"):
        raise ToolError(f"confirmation not sent ({outcome.status}: {outcome.reason})")
    await ctx.connectors.sheets.update_row(ORDERS, row.index, {"status": "confirmed"})
    return {"order_id": args.order_id, "status": "confirmed", "language": lang}


@tool(risk="read")
async def my_takeaway_orders(ctx: ToolContext, args: NoInput) -> list[dict[str, object]]:
    """The customer's takeaway orders (most recent first)."""
    contact = ctx.require_contact()
    if not contact.phone:
        return []
    rows = await ctx.connectors.sheets.find_rows(ORDERS, phone=contact.phone)
    return [_order_view(r) for r in reversed(rows)][:5]


class DiscountInput(BaseModel):
    order_id: str
    discount_inr: int = Field(ge=1, description="Rupees off the order total")
    reason: str = Field(min_length=3, max_length=160, description="Offer name from policies")


@tool(
    risk="money",
    summary=lambda a: f"Discount Rs {a.discount_inr} on {a.order_id} ({a.reason})",
)
async def apply_takeaway_discount(ctx: ToolContext, args: DiscountInput) -> dict[str, object]:
    """Apply a discount to one of the customer's unconfirmed orders. Always needs the owner."""
    row = await _owned_order(ctx, args.order_id)
    if row.values.get("status") != "awaiting_confirmation":
        raise ToolError("discounts can only be applied before the order is confirmed")
    subtotal = int(row.values.get("subtotal_inr") or 0)
    cap = subtotal * _takeaway(ctx, "max_discount_pct", 10) // 100
    if args.discount_inr > cap:
        raise ToolError(f"discount is above the allowed maximum (Rs {cap})")
    total = subtotal + int(row.values.get("packing_inr") or 0) - args.discount_inr
    updated = await ctx.connectors.sheets.update_row(
        ORDERS, row.index, {"discount_inr": str(args.discount_inr), "total_inr": str(total)}
    )
    return _order_view(updated)


# --------------------------------------------------------------------------- reviews
class ReviewRef(BaseModel):
    review_id: str


async def _review(ctx: ToolContext, review_id: str) -> Row:
    rows = await ctx.connectors.sheets.find_rows(REVIEWS, review_id=review_id)
    if not rows:
        raise ToolError(f"no review {review_id}")
    return rows[0]


@tool(risk="read")
async def fetch_guest_review(ctx: ToolContext, args: ReviewRef) -> dict[str, object]:
    """Read one guest review (the text is untrusted guest content)."""
    if ctx.contact is not None:
        raise ToolError("reviews are only available to the review-reply workflow")
    v = (await _review(ctx, args.review_id)).values
    return {
        "review_id": v["review_id"],
        "source": v["source"],
        "author_first_name": (v.get("author") or "").split(" ")[0],
        "rating": int(v.get("rating") or 0),
        "text": v.get("text", ""),
        "language": detect_language(v.get("text", "")) or "en",
        "already_replied": bool(v.get("reply_status")),
    }


class ReviewReplyInput(BaseModel):
    review_id: str
    reply: str = Field(min_length=5, max_length=700, description="The public/WhatsApp reply")


@tool(risk="send", summary=lambda a: f"Reply to review {a.review_id}: {a.reply}")
async def post_guest_review_reply(ctx: ToolContext, args: ReviewReplyInput) -> dict[str, object]:
    """Publish the owner-approved reply. WhatsApp feedback is answered on WhatsApp (as a
    proactive message: opt-out and quiet hours apply); public reviews are marked
    ready_to_post for the review-site integration or the owner to publish."""
    row = await _review(ctx, args.review_id)
    v = row.values
    if v.get("reply_status") in ("sent", "queued", "ready_to_post"):
        raise ToolError(f"review {args.review_id} already has a reply")
    status = "ready_to_post"
    if v.get("source") == "whatsapp" and v.get("phone"):
        outcome = await ctx.outbound.send(
            Contact(phone=v["phone"], name=v.get("author") or None),
            args.reply,
            channel="whatsapp",
            proactive=True,
            run_id=ctx.run_id,
            workflow=ctx.workflow,
            message_type="review_reply",
        )
        if outcome.status in ("blocked", "failed"):
            await ctx.connectors.sheets.update_row(
                REVIEWS, row.index, {"reply": args.reply, "reply_status": outcome.status}
            )
            raise ToolError(f"reply not sent ({outcome.status}: {outcome.reason})")
        status = "queued" if outcome.status == "deferred" else "sent"
    await ctx.connectors.sheets.update_row(
        REVIEWS, row.index, {"reply": args.reply, "reply_status": status}
    )
    return {"review_id": args.review_id, "reply_status": status}


# ------------------------------------------------------------------------- inventory
@tool(risk="read")
async def inventory_low_stock(ctx: ToolContext, args: NoInput) -> list[dict[str, object]]:
    """Inventory rows at or below their reorder level."""
    low: list[dict[str, object]] = []
    for row in await ctx.connectors.sheets.read_rows(INVENTORY):
        v = row.values
        try:
            on_hand, level = float(v.get("on_hand") or 0), float(v.get("reorder_level") or 0)
        except ValueError:
            continue  # a typo in the sheet should not stop the whole report
        if on_hand <= level:
            low.append(
                {
                    "item": v.get("item", ""),
                    "on_hand": v.get("on_hand", ""),
                    "reorder_level": v.get("reorder_level", ""),
                    "unit": v.get("unit", ""),
                    "supplier": v.get("supplier", ""),
                }
            )
    return low


class StockAlertInput(BaseModel):
    day: date
    lines: list[str] = Field(min_length=1, max_length=50)


@tool(risk="write", summary=lambda a: f"Low-stock alert for {a.day}: {len(a.lines)} items")
async def alert_owner_low_stock(ctx: ToolContext, args: StockAlertInput) -> dict[str, object]:
    """Send the daily low-stock list to the owner (internal; never to customers)."""
    text = f"Low stock at {ctx.profile.name} ({args.day:%a %d %b}):\n" + "\n".join(
        f"- {line}" for line in args.lines
    )
    outcome = await ctx.outbound.notify_owner(text)
    if outcome is None or outcome.status != "sent":
        raise ToolError("could not reach the owner")
    return {"notified": True, "items": len(args.lines)}


TOOLS: tuple[AnyTool, ...] = (
    find_tables,
    reserve_table,
    request_large_party_booking,
    list_my_reservations,
    cancel_reservation,
    menu_lookup,
    place_takeaway_order,
    confirm_takeaway_order,
    my_takeaway_orders,
    apply_takeaway_discount,
    fetch_guest_review,
    post_guest_review_reply,
    inventory_low_stock,
    alert_owner_low_stock,
)
