"""Logistics tools: tracking, delivery slots, rescheduling, exceptions and proof of delivery.

Store used: ``sheets`` (:class:`SheetsStore`) with three tabs:

``shipments``  awb, sender_name, sender_phone, receiver_name, receiver_phone, origin,
               destination, address_area, status, last_update, expected_delivery, rider_id,
               attempts, delivery_date, delivery_slot, pod_ref, language
``riders``     rider_id, name, phone, area, language
``pod``        awb, rider_id, received_at, photo_ref, caption

``status`` is one of ``booked``, ``in_transit``, ``out_for_delivery``, ``delivery_failed``,
``rescheduled`` or ``delivered``.

Profile keys read: ``services.delivery_slots`` (list of ``"HH:MM-HH:MM"``),
``services.max_reschedule_days`` (int, default 5). A day is a delivery day when the
profile's ``hours`` has a window on it.

Security: a customer can only see a shipment when their phone is its sender or receiver
phone, and only the receiver can reschedule it. "Missing" and "not yours" give the same
error, so AWB numbers of other customers cannot be probed. Proof-of-delivery photos are
only accepted from the rider assigned to that shipment, and the stored reference comes
from the message attachment itself, never from model input.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from pydantic import BaseModel, Field

from karya.connectors.stores import Row
from karya.events import Contact
from karya.packs.logistics.language import remember_language
from karya.tools import AnyTool, ToolContext, ToolError, tool

SHIPMENTS = "shipments"
RIDERS = "riders"
POD = "pod"
SHEET_HEADERS: dict[str, list[str]] = {
    SHIPMENTS: [
        "awb",
        "sender_name",
        "sender_phone",
        "receiver_name",
        "receiver_phone",
        "origin",
        "destination",
        "address_area",
        "status",
        "last_update",
        "expected_delivery",
        "rider_id",
        "attempts",
        "delivery_date",
        "delivery_slot",
        "pod_ref",
        "language",
    ],
    RIDERS: ["rider_id", "name", "phone", "area", "language"],
    POD: ["awb", "rider_id", "received_at", "photo_ref", "caption"],
}
RESCHEDULABLE = frozenset({"delivery_failed", "out_for_delivery", "rescheduled"})
ACTIVE_FOR_ROUTE = frozenset({"booked", "in_transit", "out_for_delivery", "rescheduled"})
DEFAULT_SLOTS = ("10:00-13:00", "14:00-17:00", "17:00-20:00")


def _phone(value: str | None) -> str:
    return "".join((value or "").split())


def _stamp(ctx: ToolContext) -> str:
    return ctx.profile.local(ctx.clock.now()).isoformat(timespec="minutes")


def configured_slots(ctx: ToolContext) -> list[str]:
    slots = ctx.profile.services.get("delivery_slots") or list(DEFAULT_SLOTS)
    return [str(s) for s in slots]


def _max_days(ctx: ToolContext) -> int:
    return int(ctx.profile.services.get("max_reschedule_days", 5))


async def find_shipment(ctx: ToolContext, awb: str) -> Row | None:
    rows = await ctx.connectors.sheets.find_rows(SHIPMENTS, awb=awb.strip())
    return rows[0] if rows else None


async def find_rider(ctx: ToolContext, *, rider_id: str = "", phone: str = "") -> Row | None:
    for row in await ctx.connectors.sheets.read_rows(RIDERS):
        if rider_id and row.values.get("rider_id", "").strip().lower() == rider_id.lower():
            return row
        if phone and _phone(row.values.get("phone")) == _phone(phone):
            return row
    return None


def _role(row: Row, contact: Contact) -> str | None:
    phone = _phone(contact.phone)
    if not phone:
        return None
    if _phone(row.values.get("receiver_phone")) == phone:
        return "receiver"
    if _phone(row.values.get("sender_phone")) == phone:
        return "sender"
    return None


async def _owned(ctx: ToolContext, awb: str, *, receiver_only: bool = False) -> tuple[Row, str]:
    contact = ctx.require_contact()
    row = await find_shipment(ctx, awb)
    role = _role(row, contact) if row else None
    if row is None or role is None or (receiver_only and role != "receiver"):
        # Same message for "missing" and "not yours".
        raise ToolError(f"no shipment {awb} linked to this phone number")
    return row, role


def _view(row: Row, role: str) -> dict[str, str]:
    v = row.values
    return {
        "awb": v.get("awb", ""),
        "your_role": role,
        "status": v.get("status", ""),
        "origin": v.get("origin", ""),
        "destination": v.get("destination", ""),
        "last_update": v.get("last_update", ""),
        "expected_delivery": v.get("expected_delivery", ""),
        "delivery_date": v.get("delivery_date", ""),
        "delivery_slot": v.get("delivery_slot", ""),
        "attempts": v.get("attempts", "0") or "0",
        "receiver_name": v.get("receiver_name", ""),
    }


# --------------------------------------------------------------------------- tools
class AwbInput(BaseModel):
    awb: str = Field(min_length=4, max_length=20, description="AWB / tracking number, e.g. SL10001")


@tool(risk="read")
async def track_shipment(ctx: ToolContext, args: AwbInput) -> dict[str, str]:
    """Status of one of the customer's shipments (they must be its sender or receiver)."""
    remember_language(ctx)
    row, role = await _owned(ctx, args.awb)
    return _view(row, role)


class SlotsInput(BaseModel):
    day: date = Field(description="Local date for redelivery, YYYY-MM-DD")


def _check_day(ctx: ToolContext, day: date) -> None:
    today = ctx.now_local().date()
    if day < today:
        raise ToolError("that date is in the past; pick today or a later day")
    if day > today + timedelta(days=_max_days(ctx)):
        raise ToolError(
            f"redelivery can be scheduled at most {_max_days(ctx)} days ahead; "
            "for later dates the team will call"
        )
    if not ctx.profile.windows_on(day):
        raise ToolError(f"no deliveries on {day:%A %d %b}; pick another day")


def _open_slots(ctx: ToolContext, day: date) -> list[str]:
    now = ctx.now_local()
    slots = []
    for slot in configured_slots(ctx):
        start = slot.split("-")[0]
        if day == now.date() and start <= f"{now:%H:%M}":
            continue  # a slot that has already started cannot be booked today
        slots.append(slot)
    return slots


@tool(risk="read")
async def logistics_delivery_slots(ctx: ToolContext, args: SlotsInput) -> dict[str, object]:
    """Redelivery slots that can still be chosen on a day."""
    remember_language(ctx)
    _check_day(ctx, args.day)
    return {
        "day": args.day.isoformat(),
        "weekday": f"{args.day:%A}",
        "slots": _open_slots(ctx, args.day),
    }


class RescheduleInput(BaseModel):
    awb: str = Field(min_length=4, max_length=20)
    day: date = Field(description="Local redelivery date, YYYY-MM-DD")
    slot: str = Field(
        description="One of the slots returned by logistics_delivery_slots, e.g. 10:00-13:00"
    )


@tool(risk="write", summary=lambda a: f"Redeliver {a.awb} on {a.day} {a.slot}")
async def logistics_reschedule_delivery(ctx: ToolContext, args: RescheduleInput) -> dict[str, str]:
    """Book a redelivery slot for a shipment addressed to this customer."""
    remember_language(ctx)
    row, role = await _owned(ctx, args.awb, receiver_only=True)
    status = row.values.get("status", "")
    if status not in RESCHEDULABLE:
        raise ToolError(f"shipment {args.awb} is '{status}' and cannot be rescheduled now")
    _check_day(ctx, args.day)
    slot = args.slot.replace(" ", "")
    if slot not in configured_slots(ctx):
        raise ToolError(f"unknown slot {args.slot!r}; choose one of {configured_slots(ctx)}")
    if slot not in _open_slots(ctx, args.day):
        raise ToolError("that slot has already started today; choose a later slot or day")
    updated = await ctx.connectors.sheets.update_row(
        SHIPMENTS,
        row.index,
        {
            "status": "rescheduled",
            "delivery_date": args.day.isoformat(),
            "delivery_slot": slot,
            "last_update": _stamp(ctx),
        },
    )
    await ctx.outbound.notify_owner(
        f"Redelivery booked by the receiver: {args.awb} on {args.day:%a %d %b}, {slot} "
        f"(rider {row.values.get('rider_id') or 'unassigned'})."
    )
    return _view(updated, role)


class FailedInput(BaseModel):
    awb: str = Field(min_length=4, max_length=20)
    reason: str = Field(default="", max_length=200, description="Rider's note; internal only")


@tool(risk="write", summary=lambda a: f"Mark {a.awb} delivery failed")
async def logistics_mark_delivery_failed(ctx: ToolContext, args: FailedInput) -> dict[str, str]:
    """Record a failed delivery attempt and tell the owner (used by the exception workflow)."""
    row = await find_shipment(ctx, args.awb)
    if row is None:
        raise ToolError(f"no shipment {args.awb}")
    attempts = int(row.values.get("attempts") or 0)
    if row.values.get("status") != "delivery_failed":
        # A re-sent event for the same attempt does not count twice.
        attempts += 1
        row = await ctx.connectors.sheets.update_row(
            SHIPMENTS,
            row.index,
            {"status": "delivery_failed", "attempts": str(attempts), "last_update": _stamp(ctx)},
        )
        await ctx.outbound.notify_owner(
            f"Delivery failed: {args.awb} (attempt {attempts}). Rider note: "
            f"{args.reason or '-'}. The receiver has been asked to pick a new slot."
        )
    v = row.values
    return {
        "awb": v.get("awb", ""),
        "attempt": str(attempts),
        "receiver_name": v.get("receiver_name", ""),
        "receiver_phone": v.get("receiver_phone", ""),
        "language": v.get("language", ""),
    }


class AwbRef(BaseModel):
    awb: str = Field(min_length=4, max_length=20)


@tool(risk="write", summary=lambda a: f"Mark {a.awb} delivered")
async def logistics_mark_delivered(ctx: ToolContext, args: AwbRef) -> dict[str, str]:
    """Mark a shipment delivered and return its rider (used by the POD workflow)."""
    row = await find_shipment(ctx, args.awb)
    if row is None:
        raise ToolError(f"no shipment {args.awb}")
    if row.values.get("status") != "delivered":
        row = await ctx.connectors.sheets.update_row(
            SHIPMENTS, row.index, {"status": "delivered", "last_update": _stamp(ctx)}
        )
    rider = await find_rider(ctx, rider_id=row.values.get("rider_id", ""))
    if rider is None:
        raise ToolError(f"shipment {args.awb} has no rider assigned")
    return {
        "awb": args.awb,
        "pod_ref": row.values.get("pod_ref", ""),
        "rider_id": rider.values.get("rider_id", ""),
        "rider_name": rider.values.get("name", ""),
        "rider_phone": rider.values.get("phone", ""),
        "rider_language": rider.values.get("language", ""),
    }


@tool(risk="write", summary=lambda a: f"Store proof of delivery for {a.awb}")
async def logistics_record_pod(ctx: ToolContext, args: AwbRef) -> dict[str, str]:
    """Store the photo attached to the current message as proof of delivery.

    Errors start with a code the workflow turns into a reply: ``not_rider``,
    ``not_assigned``, ``no_photo``.
    """
    remember_language(ctx)
    contact = ctx.require_contact()
    rider = await find_rider(ctx, phone=contact.phone or "")
    if rider is None:
        raise ToolError("not_rider: this number is not a registered rider")
    row = await find_shipment(ctx, args.awb)
    rider_id = rider.values.get("rider_id", "")
    if row is None or row.values.get("rider_id", "").lower() != rider_id.lower():
        raise ToolError(f"not_assigned: {args.awb} is not assigned to rider {rider_id}")
    event = ctx.event
    photos = [
        a
        for a in (event.attachments if event is not None else [])
        if a.kind == "image" or (a.mime_type or "").startswith("image/")
    ]
    if not photos:
        raise ToolError("no_photo: attach the delivery photo to the message")
    photo = photos[0]
    ref = photo.url or photo.filename or f"attachment:{event.id if event else ''}"
    await ctx.connectors.sheets.append_row(
        POD,
        {
            "awb": args.awb,
            "rider_id": rider_id,
            "received_at": _stamp(ctx),
            "photo_ref": ref,
            "caption": (photo.caption or (event.text if event else ""))[:200],
        },
    )
    await ctx.connectors.sheets.update_row(
        SHIPMENTS, row.index, {"pod_ref": ref, "last_update": _stamp(ctx)}
    )
    return {"awb": args.awb, "photo_ref": ref, "rider_id": rider_id}


TOOLS: tuple[AnyTool, ...] = (
    track_shipment,
    logistics_delivery_slots,
    logistics_reschedule_delivery,
    logistics_mark_delivery_failed,
    logistics_mark_delivered,
    logistics_record_pod,
)


def parse_day(value: str) -> date | None:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None
