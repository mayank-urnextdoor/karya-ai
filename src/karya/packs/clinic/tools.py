"""Clinic tools: slot search, booking, rescheduling, cancellation and visit completion.

Stores used: ``calendar`` (:class:`CalendarStore`) and ``sheets`` (:class:`SheetsStore`,
sheet ``appointments``). Profile keys read: ``services.appointment_minutes``,
``services.doctor``.

Security: customers can only see and change appointments whose attendee phone/email
matches the contact they are messaging from. This check lives in the tools, not the
prompt, so a prompt-injected model still cannot touch other patients' bookings.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from karya.connectors.stores import CalendarEvent, CalendarEventUpdate, NewCalendarEvent
from karya.events import Contact
from karya.tools import AnyTool, ToolContext, ToolError, tool

SHEET = "appointments"
SHEET_HEADERS = ["appointment_id", "date", "time", "patient_name", "phone", "status", "booked_at"]
MAX_UPCOMING_PER_CONTACT = 3
MIN_NOTICE = timedelta(minutes=30)


def _duration(ctx: ToolContext) -> timedelta:
    return timedelta(minutes=int(ctx.profile.services.get("appointment_minutes", 20)))


def _localize(ctx: ToolContext, value: datetime) -> datetime:
    """Interpret naive datetimes from the model as business-local time."""
    return value.replace(tzinfo=ctx.profile.tz) if value.tzinfo is None else value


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
        "patient_name": event.attendee_name or "",
        "date": f"{start:%Y-%m-%d}",
        "day": f"{start:%A}",
        "time": f"{start:%H:%M}",
        "status": event.status,
    }


async def _check_slot(ctx: ToolContext, start: datetime, *, ignore_id: str | None = None) -> None:
    end = start + _duration(ctx)
    if start < ctx.clock.now() + MIN_NOTICE:
        raise ToolError("that time is in the past or too soon; pick a later slot")
    local = ctx.profile.local(start)
    windows = ctx.profile.windows_on(local.date())
    if not any(
        w.start <= local.time() and (local + _duration(ctx)).time() <= w.end for w in windows
    ):
        raise ToolError(f"the clinic is not open for a full appointment at {local:%a %d %b %H:%M}")
    clashes = [
        e for e in await ctx.connectors.calendar.list_events(start, end) if e.id != ignore_id
    ]
    if clashes:
        raise ToolError("that slot is already booked; call find_free_slots for options")


async def _sheet_update(ctx: ToolContext, appointment_id: str, changes: dict[str, str]) -> None:
    sheets = ctx.connectors.sheets
    for row in await sheets.find_rows(SHEET, appointment_id=appointment_id):
        await sheets.update_row(SHEET, row.index, changes)


async def _owned_event(ctx: ToolContext, appointment_id: str) -> CalendarEvent:
    contact = ctx.require_contact()
    event = await ctx.connectors.calendar.get_event(appointment_id)
    # Same error for "missing" and "not yours" so ids of other patients cannot be probed.
    if event is None or not _owns(event, contact) or event.status != "confirmed":
        raise ToolError(f"no active appointment {appointment_id} for this customer")
    return event


# --------------------------------------------------------------------------- tools
class FindSlotsInput(BaseModel):
    day: date = Field(description="Local date to search, YYYY-MM-DD")
    part_of_day: Literal["any", "morning", "afternoon", "evening"] = "any"


@tool(risk="read")
async def find_free_slots(ctx: ToolContext, args: FindSlotsInput) -> dict[str, object]:
    """List free appointment start times on one day (local time, HH:MM)."""
    windows = ctx.profile.windows_on(args.day)
    if not windows:
        return {"day": args.day.isoformat(), "open": False, "slots": []}
    slots = await ctx.connectors.calendar.find_free_slots(
        args.day,
        windows=windows,
        duration=_duration(ctx),
        tz=ctx.profile.tz,
        not_before=ctx.clock.now() + MIN_NOTICE,
    )
    ranges = {"morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24), "any": (0, 24)}
    lo, hi = ranges[args.part_of_day]
    times = [
        f"{ctx.profile.local(s.start):%H:%M}"
        for s in slots
        if lo <= ctx.profile.local(s.start).hour < hi
    ]
    return {
        "day": args.day.isoformat(),
        "weekday": f"{args.day:%A}",
        "open": True,
        "slots": times[:8],
        "more_available": len(times) > 8,
        "minutes_per_appointment": int(_duration(ctx).total_seconds() // 60),
    }


class BookInput(BaseModel):
    start: datetime = Field(description="Local start time, e.g. 2026-12-08T10:20")
    patient_name: str = Field(min_length=2, max_length=80)
    reason: str = Field(
        default="", max_length=200, description="Short non-clinical note, e.g. 'fever', 'follow-up'"
    )


@tool(risk="write", summary=lambda a: f"Book {a.patient_name} at {a.start:%Y-%m-%d %H:%M}")
async def book_appointment(ctx: ToolContext, args: BookInput) -> dict[str, str]:
    """Book an appointment for the customer in this conversation at a free slot."""
    contact = ctx.require_contact()
    start = _localize(ctx, args.start)
    await _check_slot(ctx, start)
    calendar = ctx.connectors.calendar
    now = ctx.clock.now()
    upcoming = [
        e
        for e in await calendar.list_events(now, now + timedelta(days=60))
        if _owns(e, contact) and e.status == "confirmed"
    ]
    if len(upcoming) >= MAX_UPCOMING_PER_CONTACT:
        raise ToolError("this number already has the maximum number of upcoming appointments")
    event = await calendar.create_event(
        NewCalendarEvent(
            title=f"Consultation: {args.patient_name}",
            start=start,
            end=start + _duration(ctx),
            description=args.reason,
            attendee_name=args.patient_name,
            attendee_phone=contact.phone,
            attendee_email=contact.email,
            metadata={"channel": ctx.channel or "", "thread_id": ctx.thread_id or ""},
        )
    )
    local = ctx.profile.local(start)
    await ctx.connectors.sheets.append_row(
        SHEET,
        {
            "appointment_id": event.id,
            "date": f"{local:%Y-%m-%d}",
            "time": f"{local:%H:%M}",
            "patient_name": args.patient_name,
            "phone": contact.phone or contact.email or "",
            "status": "confirmed",
            "booked_at": ctx.profile.local(now).isoformat(timespec="minutes"),
        },
    )
    return _view(ctx, event)


class NoInput(BaseModel):
    pass


@tool(risk="read")
async def list_my_appointments(ctx: ToolContext, args: NoInput) -> list[dict[str, str]]:
    """List the customer's upcoming confirmed appointments."""
    contact = ctx.require_contact()
    now = ctx.clock.now()
    events = await ctx.connectors.calendar.list_events(now, now + timedelta(days=60))
    return [_view(ctx, e) for e in events if _owns(e, contact) and e.status == "confirmed"]


class RescheduleInput(BaseModel):
    appointment_id: str
    new_start: datetime = Field(description="Local start time, e.g. 2026-12-09T17:20")


@tool(risk="write", summary=lambda a: f"Move {a.appointment_id} to {a.new_start:%Y-%m-%d %H:%M}")
async def reschedule_appointment(ctx: ToolContext, args: RescheduleInput) -> dict[str, str]:
    """Move one of the customer's appointments to a new free slot."""
    event = await _owned_event(ctx, args.appointment_id)
    start = _localize(ctx, args.new_start)
    await _check_slot(ctx, start, ignore_id=event.id)
    updated = await ctx.connectors.calendar.update_event(
        event.id, CalendarEventUpdate(start=start, end=start + _duration(ctx))
    )
    local = ctx.profile.local(start)
    await _sheet_update(ctx, event.id, {"date": f"{local:%Y-%m-%d}", "time": f"{local:%H:%M}"})
    return _view(ctx, updated)


class AppointmentRef(BaseModel):
    appointment_id: str


@tool(risk="write", summary=lambda a: f"Cancel {a.appointment_id}")
async def cancel_appointment(ctx: ToolContext, args: AppointmentRef) -> dict[str, str]:
    """Cancel one of the customer's appointments."""
    event = await _owned_event(ctx, args.appointment_id)
    updated = await ctx.connectors.calendar.update_event(
        event.id, CalendarEventUpdate(status="cancelled")
    )
    await _sheet_update(ctx, event.id, {"status": "cancelled"})
    return _view(ctx, updated)


@tool(risk="write")
async def complete_appointment(ctx: ToolContext, args: AppointmentRef) -> dict[str, str]:
    """Mark an appointment as completed (used by the post-visit workflow, not by customers)."""
    event = await ctx.connectors.calendar.get_event(args.appointment_id)
    if event is None:
        raise ToolError(f"no appointment {args.appointment_id}")
    updated = await ctx.connectors.calendar.update_event(
        event.id, CalendarEventUpdate(status="completed")
    )
    await _sheet_update(ctx, event.id, {"status": "completed"})
    return {
        **_view(ctx, updated),
        "phone": updated.attendee_phone or "",
        "email": updated.attendee_email or "",
        "channel": str(updated.metadata.get("channel", "")),
    }


TOOLS: tuple[AnyTool, ...] = (
    find_free_slots,
    book_appointment,
    list_my_appointments,
    reschedule_appointment,
    cancel_appointment,
    complete_appointment,
)
