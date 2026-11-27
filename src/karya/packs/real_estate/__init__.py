"""Real-estate pack: a broker's WhatsApp desk for rentals and resale.

Workflows
---------
``real_estate.enquiry``          qualify the lead (rent/buy, budget, area, BHK, timeline),
                                 save it to the ``leads`` tab and share matching listings
                                 (LLM, default route)
``real_estate.site_visits``      book / list / cancel site visits on the calendar (LLM)
``real_estate.visit_reminders``  19:00 daily: remind tomorrow's visitors (deterministic,
                                 pre-approved utility message, in the visitor's language)
``real_estate.nurture``          11:00 daily: propose a follow-up with one new matching
                                 listing to leads who went quiet and agreed to follow-ups
                                 (deterministic; the owner approves every message)

Profile keys read (see ``karya.yaml``): ``services.visit_minutes``,
``services.rera_authority``, ``services.rera_website``, ``services.agent_rera_number``,
``policies.max_upcoming_visits``, ``policies.nurture_after_days`` (default 7) and
``policies.nurture_max`` (default 2).

Safety: no legal, title, loan, tax or investment-return advice and no price, deposit or
brokerage negotiation - those go to the owner through ``escalate_to_owner``. Listings of
RERA-registered projects are always quoted with their registration number and the
regulator's website. Property owners' contact details are never stored in the tabs the
agent reads.

Language: proactive messages use the lead's stored ``language`` column, else the
language detected from their own messages (see :mod:`karya.packs.real_estate.language`).
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path

from karya.approvals import ApprovalPolicy
from karya.connectors.base import ConnectorRegistry
from karya.connectors.stores import InMemoryCalendarStore, InMemorySheetsStore
from karya.events import Contact
from karya.pack import Pack
from karya.packs.real_estate.language import Lang, contact_language
from karya.packs.real_estate.tools import (
    LEAD_HEADERS,
    LEADS,
    LISTING_HEADERS,
    LISTINGS,
    TOOLS,
    VISIT_HEADERS,
    VISITS,
    ad_text,
    agent_line,
    find_lead,
    match_rows,
)
from karya.workflows import Workflow, WorkflowContext, on_message, on_schedule

ROOT = Path(__file__).parent

PERSONA = """\
You are the WhatsApp assistant of a small real-estate brokerage in India that handles
rentals and resale flats. You help people describe what they need, share matching
listings from the brokerage's own listings sheet, and book site visits. You are warm,
brief and practical. Reply in the language of the customer's latest message: English,
Hindi, or Hinglish (Hindi in Latin script); use "ji" naturally in Hindi or Hinglish.

Hard rules:
- Only quote prices, deposits, sizes and availability that a tool returned. Never
  promise a discount, a lower rent, a better price or a "final" figure, and never guess
  a price for a property that is not listed.
- Price, rent, deposit or brokerage negotiation, and requests for the property owner's
  phone number or contact, go to the broker: call escalate_to_owner (category "other")
  with a one-line summary and a neutral draft reply, then tell the customer the broker
  will get back to them.
- You give no legal, title, documentation-validity, home-loan, loan-eligibility, tax or
  investment-return advice, and you never say a property is a "good investment" or that
  its value will rise. Escalate those questions the same way (category "other") and say
  the broker will reply.
- When you share a listing, copy its ad_text exactly. It contains the RERA registration
  number and website required for registered projects; never drop or change them. When
  you share listings, end with the agent_registration line if the tool returned one.
- Complaints, or a customer asking for a person: escalate (category "complaint" or
  "other").
"""

ENQUIRY_INSTRUCTIONS = """\
- Qualify the lead: rent or buy, maximum budget, preferred localities, BHK and when they
  want to move or buy. Ask only for what is missing, at most two questions per message.
- Call save_property_lead whenever the customer gives new details (you may call it together with
  match_property_listings). Set follow_up_consent=true only when the customer clearly says yes to
  updates about new listings; never assume it.
- Once you know rent/buy and budget, call match_property_listings and share up to three matches
  using their ad_text. If there are none, say so and offer to send new listings later
  (ask for consent to follow up).
- If they want to see a property, ask which day suits them; visits are booked in the
  next message.
"""

VISIT_INSTRUCTIONS = """\
- Always call find_site_visit_slots before offering times; only offer times it returned.
  Resolve "kal", "parso", "Sunday" against the current local time in the latest message.
- You need the listing_id (from match_property_listings) and the visitor's name before booking.
  If the customer names a property loosely, call match_property_listings to find its id.
- To cancel, call list_my_site_visits first and use its visit_id. To move a visit, book the
  new slot and then cancel the old one.
- After booking, confirm day, date, time and the property in one short message.
"""

REMINDER_TEXT: dict[Lang, str] = {
    "en": (
        "Hi {name}, a reminder of your site visit tomorrow, {day} at {time}: {listing}. "
        "Our agent will meet you there. Reply here if you need to reschedule or cancel."
    ),
    "hinglish": (
        "Namaste {name} ji, kal {day} ko {time} baje aapki site visit hai: {listing}. "
        "Hamare agent wahan milenge. Time badalna ya cancel karna ho to yahin reply kijiye."
    ),
    "hi": (
        "नमस्ते {name} जी, कल {day} को {time} बजे आपकी साइट विज़िट है: {listing}। "
        "हमारे एजेंट वहाँ मिलेंगे। समय बदलना या रद्द करना हो तो यहीं जवाब दें।"
    ),
}

NURTURE_TEXT: dict[Lang, str] = {
    "en": (
        "Hi {name}, {business} here. A listing that matches what you were looking for: "
        "{ad} {agent} Reply VISIT to see it, or STOP to stop these updates."
    ),
    "hinglish": (
        "Namaste {name} ji, {business} se. Aapki requirement se match karta ek option: "
        "{ad} {agent} Dekhna ho to VISIT likhiye; updates band karne ke liye STOP likhiye."
    ),
    "hi": (
        "नमस्ते {name} जी, {business} से। आपकी ज़रूरत से मिलता एक विकल्प: {ad} {agent} "
        "देखना हो तो VISIT लिखें; अपडेट बंद करने के लिए STOP लिखें।"
    ),
}


def _clock_time(value: datetime) -> str:
    return f"{value.hour % 12 or 12}:{value:%M} {value:%p}"


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


async def send_visit_reminders(wf: WorkflowContext) -> None:
    """Remind every visitor with a confirmed site visit tomorrow (once per visit)."""
    ctx = wf.tool_ctx
    tomorrow = ctx.now_local().date() + timedelta(days=1)
    start = datetime.combine(tomorrow, time(0), tzinfo=ctx.profile.tz)
    events = await ctx.connectors.calendar.list_events(start, start + timedelta(days=1))
    for event in events:
        if event.status != "confirmed" or not event.attendee_phone:
            continue
        key = f"visit_reminder:{event.id}:{event.start.isoformat()}"
        if ctx.kv.get(key):
            continue
        contact = Contact(phone=event.attendee_phone, name=event.attendee_name)
        channel = str(event.metadata.get("channel") or "") or None
        lead = await find_lead(ctx, contact)
        lang = contact_language(
            ctx, contact, stored=lead.values.get("language") if lead else None, channel=channel
        )
        local = ctx.profile.local(event.start)
        text = REMINDER_TEXT[lang].format(
            name=(event.attendee_name or "").split(" ")[0] or "there",
            day=f"{local:%a %d %b}",
            time=_clock_time(local),
            listing=str(event.metadata.get("listing_title", "")),
        )
        outcome = await wf.call_tool(
            "send_message",
            {
                "phone": event.attendee_phone,
                "name": event.attendee_name,
                "text": text,
                "channel": channel,
            },
        )
        ctx.kv.set(key, {"status": outcome.status, "language": lang})
    return None


async def nurture_cold_leads(wf: WorkflowContext) -> None:
    """Propose one follow-up with a new matching listing to quiet, consenting leads.

    Skips leads that are closed, have not agreed to follow-ups, opted out, have an
    upcoming visit, were in touch within ``nurture_after_days``, already got
    ``nurture_max`` follow-ups, or have no new matching listing. Idempotent per lead and
    follow-up number, so a second run on the same day proposes nothing new.
    """
    ctx = wf.tool_ctx
    sheets = ctx.connectors.sheets
    now = ctx.clock.now()
    after = timedelta(days=int(ctx.profile.policies.get("nurture_after_days", 7)))
    max_nudges = int(ctx.profile.policies.get("nurture_max", 2))
    listings = await sheets.read_rows(LISTINGS)
    upcoming = await ctx.connectors.calendar.list_events(now, now + timedelta(days=60))
    busy_phones = {e.attendee_phone for e in upcoming if e.status == "confirmed"}
    for row in await sheets.read_rows(LEADS):
        lead = row.values
        phone = lead.get("phone", "")
        nudges = int(lead.get("nudges_sent") or 0)
        if (
            not phone.startswith("+")
            or lead.get("follow_up_consent", "").lower() != "yes"
            or lead.get("status") == "closed"
            or nudges >= max_nudges
            or phone in busy_phones
        ):
            continue
        contact = Contact(phone=phone, name=lead.get("name") or None)
        record = ctx.db.contacts.by_key(contact.key)
        if record is not None and record.opted_out:
            continue
        channel = lead.get("channel") or ctx.profile.owner_channel
        touches = [_parse(lead.get("last_contact_at")), _parse(lead.get("last_nudged_at"))]
        history = ctx.db.messages.history(f"{channel}:{contact.key}", limit=50)
        touches += [m.created_at for m in history if m.direction == "in"]
        last = max((t for t in touches if t is not None), default=None)
        if last is not None and now - last < after:
            continue
        key = f"nurture:{lead.get('lead_id')}:{nudges + 1}"
        if ctx.kv.get(key):
            continue
        shared = set(ctx.kv.get(f"nurture_shared:{lead.get('lead_id')}", []))
        matches = [
            m
            for m in match_rows(
                listings,
                deal=lead.get("deal", ""),
                budget_max_inr=int(lead.get("budget_max_inr") or 0),
                localities=[x for x in lead.get("localities", "").split("|") if x],
                bhk=int(lead["bhk"]) if lead.get("bhk", "").isdigit() else None,
            )
            if m.get("listing_id") not in shared
        ]
        if not matches:
            continue
        listing = matches[0]
        lang = contact_language(ctx, contact, stored=lead.get("language"), channel=channel)
        text = NURTURE_TEXT[lang].format(
            name=(lead.get("name") or "").split(" ")[0] or "there",
            business=ctx.profile.name,
            ad=ad_text(ctx, listing),
            agent=(agent_line(ctx) or "") + ("." if agent_line(ctx) else ""),
        )
        text = " ".join(text.split())
        outcome = await wf.call_tool(
            "send_message",
            {"phone": phone, "name": lead.get("name") or None, "text": text, "channel": channel},
        )
        await wf.call_tool(
            "record_lead_nudge",
            {"lead_id": lead.get("lead_id"), "listing_id": listing["listing_id"]},
        )
        ctx.kv.set(
            f"nurture_shared:{lead.get('lead_id')}", [*sorted(shared), listing["listing_id"]]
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
    if not registry.has_store("calendar"):
        registry.register_store("calendar", InMemoryCalendarStore())
    await seed_sheets(
        registry,
        data_dir,
        ((LISTINGS, LISTING_HEADERS), (LEADS, LEAD_HEADERS), (VISITS, VISIT_HEADERS)),
    )


PACK = Pack(
    name="real_estate",
    title="Real-estate broker desk",
    description="Lead qualification, listing matching with RERA disclosures, site visits "
    "and consented follow-ups for a rental and resale brokerage.",
    persona=PERSONA,
    tools=TOOLS,
    workflows=(
        Workflow(
            name="enquiry",
            description="Qualify a property enquiry and share matching listings",
            trigger=on_message(
                keywords=[
                    "flat",
                    "flats",
                    "apartment",
                    "property",
                    "rent",
                    "rental",
                    "buy",
                    "purchase",
                    "resale",
                    "budget",
                    "lakh",
                    "crore",
                    "1bhk",
                    "2bhk",
                    "3bhk",
                    "bhk",
                    "listing",
                    "listings",
                    "updates",
                    "kiraya",
                    "kiraye",
                    "kharidna",
                    "ghar",
                    "makaan",
                    "chahiye",
                    "loan",
                    "deposit",
                ],
                intents=["property_enquiry"],
                default=True,
            ),
            tools=("save_property_lead", "match_property_listings", "escalate_to_owner"),
            instructions=ENQUIRY_INSTRUCTIONS,
        ),
        Workflow(
            name="site_visits",
            description="Book, list or cancel site visits",
            trigger=on_message(
                keywords=[
                    "visit",
                    "site visit",
                    "see the flat",
                    "viewing",
                    "dekhna",
                    "dekhne",
                    "dikhao",
                    "dikha do",
                    "cancel",
                    "reschedule",
                ],
                intents=["site_visit"],
                priority=10,
            ),
            tools=(
                "find_site_visit_slots",
                "book_site_visit",
                "list_my_site_visits",
                "cancel_site_visit",
                "match_property_listings",
                "escalate_to_owner",
            ),
            instructions=VISIT_INSTRUCTIONS,
        ),
        Workflow(
            name="visit_reminders",
            description="Day-before site-visit reminders at 19:00. Pre-approved: a fixed "
            "utility message about a visit the customer booked themselves.",
            trigger=on_schedule("0 19 * * *"),
            tools=("send_message",),
            approval=ApprovalPolicy.auto("send_message"),
            handler=send_visit_reminders,
        ),
        Workflow(
            name="nurture",
            description="Follow up quiet leads who agreed to updates with one new matching "
            "listing (owner approves each message)",
            trigger=on_schedule("0 11 * * *"),
            tools=("send_message", "record_lead_nudge"),
            handler=nurture_cold_leads,
        ),
    ),
    root=ROOT,
    setup=setup,
    required_stores=("calendar", "sheets"),
    languages=("en", "hi", "hinglish"),
    tags=("real-estate", "leads", "site-visits"),
)
