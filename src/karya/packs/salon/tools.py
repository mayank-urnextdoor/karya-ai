"""Salon tools: duration-aware booking per stylist, cancellation and visit completion.

Stores used
-----------
``calendar`` (:class:`CalendarStore`): one event per appointment with
``metadata.kind == "salon"``, ``metadata.stylist`` and ``metadata.service``. One calendar
serves every chair; free time is computed per stylist from that stylist's events.

``sheets`` (:class:`SheetsStore`) tab ``customers`` (``CUSTOMER_HEADERS``): one row per
phone with the language preference, promotional opt-in (``promo_opt_in`` = ``yes``,
recorded with ``consent_at``/``consent_source``) and the last visit, which drives
rebooking nudges.

Profile keys read
-----------------
``services.menu``               list of ``{name, minutes, price_inr, rebook_weeks}``
``services.stylists``           list of ``{name, services: [menu names], off_days: [mon..]}``
``services.booking``            ``slot_step_minutes`` (15), ``min_notice_minutes`` (60),
                                ``max_upcoming_per_customer`` (3)
``services.rebooking``          ``max_per_run`` (20) - used by the nudge workflow
``services.review_link``        link included in review requests

Security: customers can only see and cancel their own appointments (matched on the
phone/email they message from); "not yours" and "missing" return the same error.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from karya.connectors.stores import (
    CalendarEvent,
    CalendarEventUpdate,
    NewCalendarEvent,
    compute_free_slots,
)
from karya.events import Contact
from karya.packs.salon.language import detect_language
from karya.tools import AnyTool, ToolContext, ToolError, tool

CUSTOMERS = "customers"
CUSTOMER_HEADERS = [
    "phone",
    "name",
    "language",
    "promo_opt_in",
    "consent_at",
    "consent_source",
    "last_visit",
    "last_service",
    "last_stylist",
]
PARTS_OF_DAY = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24), "any": (0, 24)}
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


# --------------------------------------------------------------------------- helpers
def _booking(ctx: ToolContext, key: str, default: int) -> int:
    settings = ctx.profile.services.get("booking", {})
    return int(settings.get(key, default)) if isinstance(settings, dict) else default


def _norm(value: str) -> str:
    return " ".join(value.lower().split())


def service_info(ctx: ToolContext, name: str) -> dict[str, Any]:
    for item in ctx.profile.services.get("menu", []) or []:
        if isinstance(item, dict) and _norm(str(item.get("name", ""))) == _norm(name):
            return item
    raise ToolError(f"{name!r} is not on the service menu; use an exact service name")


def _stylists(ctx: ToolContext) -> list[dict[str, Any]]:
    found = ctx.profile.services.get("stylists", []) or []
    return [s for s in found if isinstance(s, dict) and s.get("name")]


def _stylist(ctx: ToolContext, name: str) -> dict[str, Any]:
    for stylist in _stylists(ctx):
        if _norm(str(stylist["name"])) == _norm(name):
            return stylist
    raise ToolError(f"no stylist called {name!r}")


def _does(stylist: dict[str, Any], service: dict[str, Any]) -> bool:
    return _norm(str(service["name"])) in {_norm(str(s)) for s in stylist.get("services", [])}


def _works_on(stylist: dict[str, Any], day: date) -> bool:
    return WEEKDAYS[day.weekday()] not in [str(d).lower()[:3] for d in stylist.get("off_days", [])]


def _minutes(service: dict[str, Any]) -> timedelta:
    return timedelta(minutes=int(service.get("minutes", 30)))


def _localize(ctx: ToolContext, value: datetime) -> datetime:
    """Interpret naive datetimes from the model as business-local time."""
    return value.replace(tzinfo=ctx.profile.tz) if value.tzinfo is None else value


def _is_salon(event: CalendarEvent) -> bool:
    return event.metadata.get("kind") == "salon"


def _owns(event: CalendarEvent, contact: Contact) -> bool:
    if contact.phone and event.attendee_phone == contact.phone:
        return True
    return bool(
        contact.email
        and event.attendee_email
        and event.attendee_email.lower() == contact.email.lower()
    )


def _view(ctx: ToolContext, event: CalendarEvent) -> dict[str, str]:
    start = ctx.profile.local(event.start)
    return {
        "appointment_id": event.id,
        "customer_name": event.attendee_name or "",
        "service": str(event.metadata.get("service", "")),
        "stylist": str(event.metadata.get("stylist", "")),
        "date": f"{start:%Y-%m-%d}",
        "day": f"{start:%A}",
        "time": f"{start:%H:%M}",
        "status": event.status,
    }


async def _stylist_busy(
    ctx: ToolContext, stylist: str, day: date, ignore_id: str | None = None
) -> list[tuple[datetime, datetime]]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=ctx.profile.tz)
    events = await ctx.connectors.calendar.list_events(start, start + timedelta(days=1))
    return [
        (e.start, e.end)
        for e in events
        if _is_salon(e)
        and _norm(str(e.metadata.get("stylist", ""))) == _norm(stylist)
        and e.id != ignore_id
    ]


async def _free_starts(
    ctx: ToolContext, stylist: dict[str, Any], service: dict[str, Any], day: date
) -> list[datetime]:
    if not _works_on(stylist, day):
        return []
    slots = compute_free_slots(
        day,
        windows=ctx.profile.windows_on(day),
        duration=_minutes(service),
        tz=ctx.profile.tz,
        busy=await _stylist_busy(ctx, str(stylist["name"]), day),
        not_before=ctx.clock.now() + timedelta(minutes=_booking(ctx, "min_notice_minutes", 60)),
        step=timedelta(minutes=_booking(ctx, "slot_step_minutes", 15)),
    )
    return [s.start for s in slots]


async def upsert_customer(
    ctx: ToolContext, phone: str, changes: dict[str, str], *, fill_only: tuple[str, ...] = ()
) -> None:
    """Create or update the customer row; ``fill_only`` columns are only set when empty."""
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(CUSTOMERS, phone=phone)
    if not rows:
        await sheets.append_row(CUSTOMERS, {"phone": phone, **changes})
        return
    current = rows[0].values
    patch = {k: v for k, v in changes.items() if k not in fill_only or not current.get(k)}
    if patch:
        await sheets.update_row(CUSTOMERS, rows[0].index, patch)


async def customer_row(ctx: ToolContext, phone: str) -> dict[str, str]:
    rows = await ctx.connectors.sheets.find_rows(CUSTOMERS, phone=phone)
    return rows[0].values if rows else {}


# ----------------------------------------------------------------------------- tools
class FindSlotsInput(BaseModel):
    day: date = Field(description="Local date, YYYY-MM-DD")
    service: str = Field(description="Exact service name from the profile menu")
    stylist: str = Field(default="any", description="Stylist name, or 'any'")
    part_of_day: Literal["any", "morning", "afternoon", "evening"] = "any"


@tool(risk="read")
async def find_salon_slots(ctx: ToolContext, args: FindSlotsInput) -> dict[str, object]:
    """Free start times (local HH:MM) for a service on one day, per stylist who does it."""
    service = service_info(ctx, args.service)
    if not ctx.profile.windows_on(args.day):
        return {"day": args.day.isoformat(), "open": False, "stylists": {}}
    if args.stylist.strip().lower() in ("any", ""):
        candidates = [s for s in _stylists(ctx) if _does(s, service)]
    else:
        chosen = _stylist(ctx, args.stylist)
        if not _does(chosen, service):
            raise ToolError(f"{chosen['name']} does not do {service['name']}")
        candidates = [chosen]
    lo, hi = PARTS_OF_DAY[args.part_of_day]
    by_stylist: dict[str, list[str]] = {}
    for stylist in candidates:
        starts = [ctx.profile.local(s) for s in await _free_starts(ctx, stylist, service, args.day)]
        by_stylist[str(stylist["name"])] = [f"{s:%H:%M}" for s in starts if lo <= s.hour < hi][:8]
    return {
        "day": args.day.isoformat(),
        "weekday": f"{args.day:%A}",
        "open": True,
        "service": service["name"],
        "minutes": int(_minutes(service).total_seconds() // 60),
        "price_inr": int(service.get("price_inr", 0)),
        "stylists": by_stylist,
    }


class BookInput(BaseModel):
    start: datetime = Field(description="Local start time, e.g. 2026-12-09T18:30")
    service: str = Field(description="Exact service name from the profile menu")
    stylist: str = Field(description="Stylist name returned by find_salon_slots")
    customer_name: str = Field(min_length=2, max_length=80)


@tool(
    risk="write",
    summary=lambda a: (
        f"Book {a.service} with {a.stylist} for {a.customer_name} at {a.start:%Y-%m-%d %H:%M}"
    ),
)
async def book_salon_appointment(ctx: ToolContext, args: BookInput) -> dict[str, str]:
    """Book a service with a stylist for the customer in this conversation."""
    contact = ctx.require_contact()
    service = service_info(ctx, args.service)
    stylist = _stylist(ctx, args.stylist)
    if not _does(stylist, service):
        raise ToolError(f"{stylist['name']} does not do {service['name']}")
    start = _localize(ctx, args.start)
    local = ctx.profile.local(start)
    if start not in await _free_starts(ctx, stylist, service, local.date()):
        raise ToolError(
            f"{stylist['name']} is not free for {service['name']} at {local:%a %d %b %H:%M}; "
            "call find_salon_slots for options"
        )
    now = ctx.clock.now()
    calendar = ctx.connectors.calendar
    upcoming = [
        e
        for e in await calendar.list_events(now, now + timedelta(days=90))
        if _is_salon(e) and _owns(e, contact) and e.status == "confirmed"
    ]
    if len(upcoming) >= _booking(ctx, "max_upcoming_per_customer", 3):
        raise ToolError("this number already has the maximum number of upcoming bookings")
    language = detect_language(ctx.event.text) if ctx.event is not None else None
    event = await calendar.create_event(
        NewCalendarEvent(
            title=f"{service['name']} with {stylist['name']}: {args.customer_name}",
            start=start,
            end=start + _minutes(service),
            attendee_name=args.customer_name,
            attendee_phone=contact.phone,
            attendee_email=contact.email,
            metadata={
                "kind": "salon",
                "service": service["name"],
                "stylist": stylist["name"],
                "channel": ctx.channel or "",
                "thread_id": ctx.thread_id or "",
                "language": language or "",
            },
        )
    )
    if contact.phone:
        await upsert_customer(
            ctx,
            contact.phone,
            {"name": args.customer_name, "language": language or ""},
            fill_only=("name", "language"),
        )
    return {**_view(ctx, event), "price_inr": str(service.get("price_inr", ""))}


class NoInput(BaseModel):
    pass


@tool(risk="read")
async def list_my_salon_bookings(ctx: ToolContext, args: NoInput) -> list[dict[str, str]]:
    """The customer's upcoming confirmed salon appointments."""
    contact = ctx.require_contact()
    now = ctx.clock.now()
    events = await ctx.connectors.calendar.list_events(now, now + timedelta(days=90))
    return [
        _view(ctx, e)
        for e in events
        if _is_salon(e) and _owns(e, contact) and e.status == "confirmed"
    ]


class AppointmentRef(BaseModel):
    appointment_id: str


@tool(risk="write", summary=lambda a: f"Cancel {a.appointment_id}")
async def cancel_salon_booking(ctx: ToolContext, args: AppointmentRef) -> dict[str, str]:
    """Cancel one of the customer's appointments (no fee is ever charged by this tool)."""
    contact = ctx.require_contact()
    event = await ctx.connectors.calendar.get_event(args.appointment_id)
    # Same error for "missing" and "not yours" so other customers' ids cannot be probed.
    if event is None or not _is_salon(event) or not _owns(event, contact):
        raise ToolError(f"no active booking {args.appointment_id} for this customer")
    if event.status != "confirmed":
        raise ToolError(f"no active booking {args.appointment_id} for this customer")
    updated = await ctx.connectors.calendar.update_event(
        event.id, CalendarEventUpdate(status="cancelled")
    )
    return _view(ctx, updated)


@tool(risk="write")
async def complete_salon_visit(ctx: ToolContext, args: AppointmentRef) -> dict[str, str]:
    """Mark a visit completed and record it as the customer's last visit (staff/system
    only; not available to customers)."""
    if ctx.contact is not None:
        raise ToolError("visits are completed by the salon, not from a customer chat")
    event = await ctx.connectors.calendar.get_event(args.appointment_id)
    if event is None or not _is_salon(event) or event.status == "cancelled":
        raise ToolError(f"no appointment {args.appointment_id}")
    updated = event
    if event.status != "completed":
        updated = await ctx.connectors.calendar.update_event(
            event.id, CalendarEventUpdate(status="completed")
        )
    view = _view(ctx, updated)
    if updated.attendee_phone:
        await upsert_customer(
            ctx,
            updated.attendee_phone,
            {
                "name": updated.attendee_name or "",
                "last_visit": view["date"],
                "last_service": view["service"],
                "last_stylist": view["stylist"],
            },
            fill_only=("name",),
        )
    return {
        **view,
        "phone": updated.attendee_phone or "",
        "email": updated.attendee_email or "",
        "channel": str(updated.metadata.get("channel", "")),
        "language": str(updated.metadata.get("language", "")),
    }


TOOLS: tuple[AnyTool, ...] = (
    find_salon_slots,
    book_salon_appointment,
    list_my_salon_bookings,
    cancel_salon_booking,
    complete_salon_visit,
)
