"""Real-estate tools: lead qualification, listing matching and site-visit scheduling.

Stores used: ``sheets`` (tabs ``listings``, ``leads``, ``visits``) and ``calendar`` (one
calendar for site visits).

Profile keys read:

* ``services.visit_minutes`` - length of a site-visit slot (default 60)
* ``services.rera_authority`` - e.g. ``MahaRERA``; used in RERA lines
* ``services.rera_website`` - the regulator's website, shown next to project numbers
* ``services.agent_rera_number`` - the agent's own registration number
* ``policies.max_upcoming_visits`` - per contact (default 3)

Security and compliance, enforced here rather than in the prompt:

* a customer only ever reads or changes **their own** lead row and visits (matched on
  the phone/email they are messaging from); a visit that is missing and a visit that
  belongs to someone else produce the same error;
* listing output never contains the property owner's contact details (they are not in
  the ``listings`` tab at all);
* every listing of a RERA-registered project carries a ready-made ``ad_text`` that
  includes the project registration number and the regulator's website, so the model
  can quote it verbatim.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from karya.connectors.stores import CalendarEvent, CalendarEventUpdate, NewCalendarEvent, Row
from karya.events import Contact
from karya.packs.real_estate.language import Lang, remember_language
from karya.tools import AnyTool, ToolContext, ToolError, tool

LISTINGS = "listings"
LEADS = "leads"
VISITS = "visits"
LISTING_HEADERS = [
    "listing_id",
    "title",
    "deal",
    "locality",
    "city",
    "bhk",
    "price_inr",
    "deposit_inr",
    "area_sqft",
    "furnishing",
    "available_from",
    "status",
    "project",
    "rera_number",
    "listed_on",
]
LEAD_HEADERS = [
    "lead_id",
    "phone",
    "name",
    "deal",
    "budget_max_inr",
    "localities",
    "bhk",
    "timeline",
    "status",
    "language",
    "follow_up_consent",
    "consent_at",
    "channel",
    "created_at",
    "last_contact_at",
    "nudges_sent",
    "last_nudged_at",
]
VISIT_HEADERS = [
    "visit_id",
    "listing_id",
    "date",
    "time",
    "visitor_name",
    "phone",
    "status",
    "booked_at",
]
MIN_NOTICE = timedelta(hours=2)
Deal = Literal["rent", "sale"]


# --------------------------------------------------------------------------- helpers
def _stamp(ctx: ToolContext) -> str:
    return ctx.now_local().isoformat(timespec="minutes")


def _int(value: str | None) -> int:
    try:
        return int(str(value or "").replace(",", "").strip())
    except ValueError:
        return 0


def _group_indian(amount: int) -> str:
    digits = str(amount)
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    parts: list[str] = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join([*parts, tail])


def format_inr(amount: int) -> str:
    """Rs amounts the Indian way: ``Rs 35,000``, ``Rs 82 lakh``, ``Rs 1.15 crore``."""
    if amount >= 10_000_000:
        return f"Rs {amount / 10_000_000:.2f}".rstrip("0").rstrip(".") + " crore"
    if amount >= 100_000:
        return f"Rs {amount / 100_000:.2f}".rstrip("0").rstrip(".") + " lakh"
    return f"Rs {_group_indian(amount)}"


def rera_line(ctx: ToolContext, rera_number: str) -> str:
    """The disclosure an ad for a registered project must carry (number + website)."""
    authority = str(ctx.profile.services.get("rera_authority", "RERA"))
    website = str(ctx.profile.services.get("rera_website", "")).strip()
    line = f"{authority} reg. no. {rera_number}"
    return f"{line} ({website})" if website else line


def agent_line(ctx: ToolContext) -> str | None:
    number = str(ctx.profile.services.get("agent_rera_number", "")).strip()
    if not number:
        return None
    authority = str(ctx.profile.services.get("rera_authority", "RERA"))
    return f"Agent {authority} reg. no. {number}"


def ad_text(ctx: ToolContext, listing: dict[str, str]) -> str:
    """One-line listing summary; includes the RERA disclosure when the project has one."""
    price = format_inr(_int(listing.get("price_inr")))
    if listing.get("deal") == "rent":
        price += "/month"
        deposit = _int(listing.get("deposit_inr"))
        if deposit:
            price += f" + {format_inr(deposit)} deposit"
    parts = [
        f"{listing.get('title', '')}, {listing.get('locality', '')}: "
        f"{listing.get('bhk', '')} BHK, {listing.get('area_sqft', '')} sq ft, "
        f"{listing.get('furnishing', '')}, {price}, available from "
        f"{listing.get('available_from', '')}."
    ]
    if listing.get("rera_number", "").strip():
        parts.append(rera_line(ctx, listing["rera_number"].strip()) + ".")
    return " ".join(parts)


def listing_view(ctx: ToolContext, listing: dict[str, str]) -> dict[str, object]:
    view: dict[str, object] = {
        "listing_id": listing.get("listing_id", ""),
        "title": listing.get("title", ""),
        "deal": listing.get("deal", ""),
        "locality": listing.get("locality", ""),
        "bhk": _int(listing.get("bhk")),
        "price": format_inr(_int(listing.get("price_inr"))),
        "price_inr": _int(listing.get("price_inr")),
        "area_sqft": _int(listing.get("area_sqft")),
        "available_from": listing.get("available_from", ""),
        "ad_text": ad_text(ctx, listing),
    }
    if listing.get("deal") == "rent":
        view["deposit_inr"] = _int(listing.get("deposit_inr"))
    if listing.get("rera_number", "").strip():
        view["rera"] = rera_line(ctx, listing["rera_number"].strip())
    return view


def match_rows(
    rows: list[Row],
    *,
    deal: str,
    budget_max_inr: int,
    localities: list[str],
    bhk: int | None,
) -> list[dict[str, str]]:
    """Available listings within budget, best locality matches first."""
    wanted = [loc.strip().lower() for loc in localities if loc.strip()]
    found: list[tuple[int, int, dict[str, str]]] = []
    for row in rows:
        v = row.values
        if v.get("status", "").strip().lower() != "available":
            continue
        if v.get("deal", "").strip().lower() != deal:
            continue
        price = _int(v.get("price_inr"))
        if price <= 0 or price > budget_max_inr:
            continue
        if bhk is not None and _int(v.get("bhk")) != bhk:
            continue
        locality = v.get("locality", "").lower()
        local_hit = not wanted or any(w in locality or locality in w for w in wanted)
        if not local_hit:
            continue
        found.append((0 if wanted else 1, budget_max_inr - price, v))
    found.sort(key=lambda item: (item[0], item[1]))
    return [v for _, _, v in found]


def _owns(event: CalendarEvent, contact: Contact) -> bool:
    if contact.phone and event.attendee_phone == contact.phone:
        return True
    return bool(
        contact.email
        and event.attendee_email
        and event.attendee_email.lower() == contact.email.lower()
    )


def _contact_id(contact: Contact) -> str:
    return contact.phone or (contact.email or "").lower()


async def find_lead(ctx: ToolContext, contact: Contact) -> Row | None:
    rows = await ctx.connectors.sheets.find_rows(LEADS, phone=_contact_id(contact))
    return rows[0] if rows else None


async def _listing(ctx: ToolContext, listing_id: str) -> dict[str, str]:
    rows = await ctx.connectors.sheets.find_rows(LISTINGS, listing_id=listing_id.strip())
    if not rows or rows[0].values.get("status", "").lower() != "available":
        raise ToolError(
            f"listing {listing_id} is not available; call match_property_listings for options"
        )
    return rows[0].values


def _duration(ctx: ToolContext) -> timedelta:
    return timedelta(minutes=int(ctx.profile.services.get("visit_minutes", 60)))


def _localize(ctx: ToolContext, value: datetime) -> datetime:
    return value.replace(tzinfo=ctx.profile.tz) if value.tzinfo is None else value


def _visit_view(ctx: ToolContext, event: CalendarEvent) -> dict[str, str]:
    start = ctx.profile.local(event.start)
    return {
        "visit_id": event.id,
        "listing_id": str(event.metadata.get("listing_id", "")),
        "listing": str(event.metadata.get("listing_title", "")),
        "visitor_name": event.attendee_name or "",
        "date": f"{start:%Y-%m-%d}",
        "day": f"{start:%A}",
        "time": f"{start:%H:%M}",
        "status": event.status,
    }


# ----------------------------------------------------------------------- lead tools
class LeadInput(BaseModel):
    name: str | None = Field(default=None, max_length=80, description="Customer's name")
    deal: Deal | None = Field(default=None, description="'rent' or 'sale' (buying)")
    budget_max_inr: int | None = Field(
        default=None,
        gt=0,
        description="Maximum budget in rupees: monthly rent for rentals, total price for "
        "purchases (e.g. 35000 for 35k/month, 9000000 for 90 lakh)",
    )
    localities: list[str] = Field(
        default_factory=list, max_length=5, description="Preferred areas, e.g. ['Baner']"
    )
    bhk: int | None = Field(default=None, ge=1, le=6, description="Bedrooms (BHK)")
    timeline: str | None = Field(
        default=None, max_length=60, description="When they want to move or buy, as said"
    )
    follow_up_consent: bool | None = Field(
        default=None,
        description="True ONLY if the customer explicitly agreed to get follow-up messages "
        "about new listings; False if they declined; leave empty otherwise",
    )
    language: Lang | None = Field(
        default=None, description="Language the customer writes in, if clear"
    )


@tool(risk="write", summary=lambda a: f"Save lead requirements: {a.model_dump(exclude_none=True)}")
async def save_property_lead(ctx: ToolContext, args: LeadInput) -> dict[str, object]:
    """Create or update the lead record of the customer in this conversation (budget,
    areas, BHK, timeline, rent or buy, follow-up consent). Returns which qualification
    details are still missing."""
    contact = ctx.require_contact()
    detected = remember_language(ctx)
    sheets = ctx.connectors.sheets
    existing = await find_lead(ctx, contact)
    now = _stamp(ctx)
    values: dict[str, str] = dict(existing.values) if existing else {}
    changes: dict[str, str] = {"last_contact_at": now}
    if args.name:
        changes["name"] = args.name
    elif not values.get("name") and contact.name:
        changes["name"] = contact.name
    if args.deal:
        changes["deal"] = args.deal
    if args.budget_max_inr:
        changes["budget_max_inr"] = str(args.budget_max_inr)
    if args.localities:
        changes["localities"] = "|".join(loc.strip() for loc in args.localities if loc.strip())
    if args.bhk:
        changes["bhk"] = str(args.bhk)
    if args.timeline:
        changes["timeline"] = args.timeline
    language = args.language or detected
    if language:
        changes["language"] = language
    if args.follow_up_consent is True:
        changes["follow_up_consent"] = "yes"
        changes["consent_at"] = now
    elif args.follow_up_consent is False:
        changes["follow_up_consent"] = "no"
        changes["consent_at"] = now
    merged = {**values, **changes}
    required = ("deal", "budget_max_inr", "localities", "bhk", "timeline")
    missing = [key for key in required if not merged.get(key)]
    if merged.get("status") not in ("visit_booked", "closed"):
        changes["status"] = "qualified" if not missing else "new"
    if existing is None:
        count = len(await sheets.read_rows(LEADS))
        row = await sheets.append_row(
            LEADS,
            {
                **changes,
                "lead_id": f"LD-{count + 1:04d}",
                "phone": _contact_id(contact),
                "channel": ctx.channel or "",
                "created_at": now,
                "nudges_sent": "0",
                "follow_up_consent": changes.get("follow_up_consent", "no"),
            },
        )
    else:
        row = await sheets.update_row(LEADS, existing.index, changes)
    return {
        "lead_id": row.values["lead_id"],
        "status": row.values["status"],
        "missing": missing,
        "follow_up_consent": row.values.get("follow_up_consent") == "yes",
    }


class MatchInput(BaseModel):
    deal: Deal = Field(description="'rent' or 'sale'")
    budget_max_inr: int = Field(gt=0, description="Maximum rent per month or total price, Rs")
    localities: list[str] = Field(default_factory=list, max_length=5)
    bhk: int | None = Field(default=None, ge=1, le=6)
    limit: int = Field(default=3, ge=1, le=5)


@tool(risk="read")
async def match_property_listings(ctx: ToolContext, args: MatchInput) -> dict[str, object]:
    """Find available listings within the customer's budget. Quote each listing's
    ad_text as given; it carries the RERA disclosure required for registered projects."""
    remember_language(ctx)
    rows = await ctx.connectors.sheets.read_rows(LISTINGS)
    found = match_rows(
        rows,
        deal=args.deal,
        budget_max_inr=args.budget_max_inr,
        localities=args.localities,
        bhk=args.bhk,
    )
    result: dict[str, object] = {
        "matches": [listing_view(ctx, v) for v in found[: args.limit]],
        "more_available": len(found) > args.limit,
    }
    agent = agent_line(ctx)
    if agent:
        result["agent_registration"] = agent
    if not found:
        result["note"] = (
            "No available listing fits. Do not suggest prices or properties that are not "
            "listed; offer to save the requirement and share new listings later."
        )
    return result


# ---------------------------------------------------------------------- visit tools
class SlotsInput(BaseModel):
    day: date = Field(description="Local date, YYYY-MM-DD")
    part_of_day: Literal["any", "morning", "afternoon", "evening"] = "any"


@tool(risk="read")
async def find_site_visit_slots(ctx: ToolContext, args: SlotsInput) -> dict[str, object]:
    """List free site-visit start times on one day (local time, HH:MM)."""
    remember_language(ctx)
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
        "slots": times[:6],
        "minutes_per_visit": int(_duration(ctx).total_seconds() // 60),
    }


class BookVisitInput(BaseModel):
    listing_id: str = Field(description="listing_id from match_property_listings, e.g. L-104")
    start: datetime = Field(description="Local start time, e.g. 2026-12-12T11:00")
    visitor_name: str = Field(min_length=2, max_length=80)


@tool(
    risk="write",
    summary=lambda a: f"Site visit {a.listing_id} for {a.visitor_name} at {a.start:%Y-%m-%d %H:%M}",
)
async def book_site_visit(ctx: ToolContext, args: BookVisitInput) -> dict[str, str]:
    """Book a site visit to an available listing for the customer in this conversation."""
    contact = ctx.require_contact()
    remember_language(ctx)
    listing = await _listing(ctx, args.listing_id)
    start = _localize(ctx, args.start)
    end = start + _duration(ctx)
    if start < ctx.clock.now() + MIN_NOTICE:
        raise ToolError("that time is in the past or too soon; pick a later slot")
    local = ctx.profile.local(start)
    if not any(
        w.start <= local.time() and ctx.profile.local(end).time() <= w.end
        for w in ctx.profile.windows_on(local.date())
    ):
        raise ToolError(f"site visits are not possible at {local:%a %d %b %H:%M}")
    calendar = ctx.connectors.calendar
    if await calendar.list_events(start, end):
        raise ToolError("that slot is taken; call find_site_visit_slots for options")
    now = ctx.clock.now()
    limit = int(ctx.profile.policies.get("max_upcoming_visits", 3))
    upcoming = [
        e for e in await calendar.list_events(now, now + timedelta(days=60)) if _owns(e, contact)
    ]
    if len(upcoming) >= limit:
        raise ToolError("this number already has the maximum number of upcoming visits")
    event = await calendar.create_event(
        NewCalendarEvent(
            title=f"Site visit: {listing['title']} ({args.visitor_name})",
            start=start,
            end=end,
            description=f"{listing['listing_id']} {listing['locality']}",
            attendee_name=args.visitor_name,
            attendee_phone=contact.phone,
            attendee_email=contact.email,
            metadata={
                "listing_id": listing["listing_id"],
                "listing_title": f"{listing['title']}, {listing['locality']}",
                "channel": ctx.channel or "",
            },
        )
    )
    await ctx.connectors.sheets.append_row(
        VISITS,
        {
            "visit_id": event.id,
            "listing_id": listing["listing_id"],
            "date": f"{local:%Y-%m-%d}",
            "time": f"{local:%H:%M}",
            "visitor_name": args.visitor_name,
            "phone": _contact_id(contact),
            "status": "confirmed",
            "booked_at": _stamp(ctx),
        },
    )
    lead = await find_lead(ctx, contact)
    if lead is not None and lead.values.get("status") != "closed":
        await ctx.connectors.sheets.update_row(
            LEADS, lead.index, {"status": "visit_booked", "last_contact_at": _stamp(ctx)}
        )
    return _visit_view(ctx, event)


class NoInput(BaseModel):
    pass


@tool(risk="read")
async def list_my_site_visits(ctx: ToolContext, args: NoInput) -> list[dict[str, str]]:
    """List the customer's upcoming site visits."""
    contact = ctx.require_contact()
    remember_language(ctx)
    now = ctx.clock.now()
    events = await ctx.connectors.calendar.list_events(now, now + timedelta(days=60))
    return [_visit_view(ctx, e) for e in events if _owns(e, contact) and e.status == "confirmed"]


class VisitRef(BaseModel):
    visit_id: str = Field(description="visit_id from list_my_site_visits")


@tool(risk="write", summary=lambda a: f"Cancel site visit {a.visit_id}")
async def cancel_site_visit(ctx: ToolContext, args: VisitRef) -> dict[str, str]:
    """Cancel one of the customer's own upcoming site visits."""
    contact = ctx.require_contact()
    remember_language(ctx)
    event = await ctx.connectors.calendar.get_event(args.visit_id)
    # Same error for "missing" and "not yours" so other people's visit ids cannot be probed.
    if event is None or not _owns(event, contact) or event.status != "confirmed":
        raise ToolError(f"no upcoming visit {args.visit_id} for this customer")
    updated = await ctx.connectors.calendar.update_event(
        event.id, CalendarEventUpdate(status="cancelled")
    )
    sheets = ctx.connectors.sheets
    for row in await sheets.find_rows(VISITS, visit_id=event.id):
        await sheets.update_row(VISITS, row.index, {"status": "cancelled"})
    return _visit_view(ctx, updated)


# ------------------------------------------------------------- internal (handlers only)
class NudgeInput(BaseModel):
    lead_id: str
    listing_id: str


@tool(risk="write")
async def record_lead_nudge(ctx: ToolContext, args: NudgeInput) -> dict[str, str]:
    """Record that a follow-up was proposed to a lead (used by the nurture job only)."""
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(LEADS, lead_id=args.lead_id)
    if not rows:
        raise ToolError(f"no lead {args.lead_id}")
    row = rows[0]
    status = row.values.get("status", "")
    updated = await sheets.update_row(
        LEADS,
        row.index,
        {
            "nudges_sent": str(_int(row.values.get("nudges_sent")) + 1),
            "last_nudged_at": _stamp(ctx),
            "status": status if status in ("visit_booked", "closed") else "cold",
        },
    )
    return {"lead_id": args.lead_id, "nudges_sent": updated.values["nudges_sent"]}


TOOLS: tuple[AnyTool, ...] = (
    save_property_lead,
    match_property_listings,
    find_site_visit_slots,
    book_site_visit,
    list_my_site_visits,
    cancel_site_visit,
    record_lead_nudge,
)
