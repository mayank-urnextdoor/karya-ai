"""Salon pack: stylist bookings, reminders, rebooking nudges and review requests.

Workflows
---------
``salon.booking``      default route: prices, timings, booking a service with a stylist
                       (duration-aware slots per stylist), listing and cancelling (LLM).
``salon.reminders``    18:00 daily: remind tomorrow's customers in their language
                       (deterministic). Pre-approved: a reminder of a booking the customer
                       made themselves is a transactional message the owner signs off on in
                       bulk; the gateway still applies opt-out, quiet hours and rate limits.
``salon.rebooking``    11:00 daily: customers who opted in to offers (``promo_opt_in`` =
                       yes in the ``customers`` tab) and whose last service is older than
                       its ``rebook_weeks`` get a nudge in their language. These are
                       promotional, so every nudge waits for the owner; opted-out customers
                       and customers with an upcoming booking are skipped; quiet hours
                       defer delivery. One nudge per customer per last visit.
``salon.review_request`` on ``visit.completed`` (``raw.appointment_id``): mark the visit
                       done, record it as the last visit and ask for a review (owner
                       approves each request by default).

Skin, scalp, hair-loss, allergy or any medical question is escalated to the owner; the
assistant gives no treatment advice. Profile keys: see :mod:`karya.packs.salon.tools`.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

from karya.approvals import ApprovalPolicy
from karya.connectors.base import ConnectorRegistry
from karya.connectors.stores import InMemoryCalendarStore, InMemorySheetsStore
from karya.events import Contact
from karya.pack import Pack
from karya.packs.salon.language import contact_language, pick
from karya.packs.salon.tools import (
    CUSTOMER_HEADERS,
    CUSTOMERS,
    TOOLS,
    customer_row,
    service_info,
)
from karya.tools import ToolError
from karya.workflows import Workflow, WorkflowContext, on_event, on_message, on_schedule

ROOT = Path(__file__).parent

PERSONA = """\
You are the WhatsApp assistant of a neighbourhood unisex salon in India. You help
customers with services and prices, timings, and booking, checking or cancelling
appointments with a stylist. Be friendly and brief. Reply in the language the customer
writes in: English, Hindi (Devanagari) or Hinglish (Hindi in Latin script); use "ji"
naturally in Hindi or Hinglish.

Never do these:
- No skin, scalp, hair-loss or medical advice: do not diagnose (dandruff, rashes,
  hair fall, infections, reactions), recommend treatments or products for a condition,
  or say a service is safe for a condition, pregnancy or an allergy. Call
  escalate_to_owner (category "medical") with a summary and a draft_reply that gives no
  advice (e.g. that a senior stylist will reply and a dermatologist is the right person
  for medical concerns), then tell the customer the salon will get back to them. For a
  reaction happening now (swelling, burning, breathing trouble), tell them to rinse,
  stop the product and seek medical help or call 112 first.
- Never invent services, prices, offers, packages or discounts; use only the profile.
  Questions about package or membership balances, refunds, cancellation fees or
  complaints go to escalate_to_owner (category "billing" or "complaint").
- Never share other customers' bookings.
If a customer asks for a person, use escalate_to_owner.
"""

BOOKING_INSTRUCTIONS = """\
- Prices, durations and timings come from the business profile.
- Always call find_salon_slots before offering times and only offer times it returned,
  naming the stylist. Resolve "today", "tomorrow", "kal", "parso", weekdays against the
  current local time in the latest message.
- Use the exact service name from the profile menu. If the customer wants two services
  (e.g. haircut and beard), use the combined service if the menu has one.
- Before booking, have the service, the stylist, the exact time and a name.
- To cancel, call list_my_salon_bookings first and use its appointment_id. Mention the
  cancellation policy once; never charge or promise to waive a fee.
- After a booking succeeds, confirm service, stylist, day, date and time in one message.
- If a tool returns an ERROR, explain briefly and offer alternatives.
"""


def _clock(value: datetime) -> str:
    return f"{value.hour % 12 or 12}:{value:%M} {value:%p}"


def _first(name: str | None) -> str:
    return (name or "").split(" ")[0]


async def send_reminders(wf: WorkflowContext) -> None:
    """Remind every customer with a booking tomorrow (once per booking and start time)."""
    ctx = wf.tool_ctx
    tomorrow = ctx.now_local().date() + timedelta(days=1)
    start = datetime.combine(tomorrow, time(0), tzinfo=ctx.profile.tz)
    events = await ctx.connectors.calendar.list_events(start, start + timedelta(days=1))
    for event in events:
        if event.metadata.get("kind") != "salon" or event.status != "confirmed":
            continue
        if not event.attendee_phone:
            continue
        key = f"reminder:{event.id}:{event.start.isoformat()}"
        if ctx.kv.get(key):
            continue
        local = ctx.profile.local(event.start)
        contact = Contact(phone=event.attendee_phone, name=event.attendee_name)
        stored = str(event.metadata.get("language", "")) or (
            await customer_row(ctx, event.attendee_phone)
        ).get("language")
        lang = contact_language(ctx, contact, stored=stored)
        name, salon = _first(event.attendee_name), ctx.profile.name
        service, stylist = event.metadata.get("service", ""), event.metadata.get("stylist", "")
        day, at = f"{local:%a %d %b}", _clock(local)
        text = pick(
            lang,
            en=(
                f"Hi {name}, a reminder of your {service} with {stylist} at {salon} "
                f"tomorrow, {day} at {at}. Reply here if you need to change it."
            ),
            hi=(
                f"नमस्ते {name} जी, कल {day}, {at} पर {salon} में {stylist} के साथ "
                f"आपकी {service} की बुकिंग है। बदलना हो तो यहीं जवाब दें।"
            ),
            hinglish=(
                f"Hi {name} ji, kal {day}, {at} pe {salon} mein {stylist} ke saath "
                f"aapka {service} appointment hai. Badalna ho to yahin reply kijiye."
            ),
        )
        outcome = await wf.call_tool(
            "send_message",
            {
                "phone": event.attendee_phone,
                "name": event.attendee_name,
                "text": text,
                "channel": event.metadata.get("channel") or None,
            },
        )
        ctx.kv.set(key, {"status": outcome.status, "language": lang})
    return None


async def rebooking_nudges(wf: WorkflowContext) -> None:
    """Propose a rebooking nudge to opted-in customers whose service interval has passed."""
    ctx = wf.tool_ctx
    today = ctx.now_local().date()
    settings = ctx.profile.services.get("rebooking", {})
    limit = int(settings.get("max_per_run", 20)) if isinstance(settings, dict) else 20
    now = ctx.clock.now()
    booked = {
        e.attendee_phone
        for e in await ctx.connectors.calendar.list_events(now, now + timedelta(days=90))
        if e.metadata.get("kind") == "salon" and e.status == "confirmed"
    }
    proposed = 0
    for row in await ctx.connectors.sheets.read_rows(CUSTOMERS):
        v = row.values
        phone = v.get("phone", "").strip()
        if not phone or v.get("promo_opt_in", "").strip().lower() != "yes":
            continue  # promotional: only with a recorded opt-in
        try:
            last = date.fromisoformat(v.get("last_visit", ""))
            service = service_info(ctx, v.get("last_service", ""))
        except (ValueError, ToolError):
            continue
        weeks = int(service.get("rebook_weeks", 0) or 0)
        if weeks <= 0 or today < last + timedelta(weeks=weeks) or phone in booked:
            continue
        record = ctx.db.contacts.by_key(Contact(phone=phone).key)
        if record is not None and record.opted_out:
            continue  # do not even bother the owner
        key = f"nudge:{phone}:{last.isoformat()}"
        if ctx.kv.get(key):
            continue
        if proposed >= limit:
            break
        lang = contact_language(ctx, Contact(phone=phone), stored=v.get("language"))
        name, salon, svc = _first(v.get("name")), ctx.profile.name, service["name"]
        ago = (today - last).days // 7
        text = pick(
            lang,
            en=(
                f"Hi {name}, it's been about {ago} weeks since your {svc} at {salon}. "
                "Shall we book your next visit? Reply with a day that suits you. "
                "Reply STOP to stop these messages."
            ),
            hi=(
                f"नमस्ते {name} जी, {salon} में आपकी पिछली {svc} को लगभग {ago} हफ़्ते हो "
                "गए। क्या अगली बुकिंग कर दें? सुविधा का दिन बताइए। ये संदेश बंद करने के "
                "लिए STOP भेजें।"
            ),
            hinglish=(
                f"Hi {name} ji, {salon} mein aapke last {svc} ko lagbhag {ago} hafte ho "
                "gaye. Agla appointment book karein? Jo din suit kare, reply kijiye. "
                "Ye messages band karne ke liye STOP bhejein."
            ),
        )
        outcome = await wf.call_tool(
            "send_message", {"phone": phone, "name": v.get("name") or None, "text": text}
        )
        ctx.kv.set(key, {"status": outcome.status, "approval_id": outcome.approval_id})
        proposed += 1
    return None


async def request_review(wf: WorkflowContext) -> None:
    """After a visit: record it and ask the customer for a review (once per visit)."""
    appointment_id = str(wf.event.raw.get("appointment_id", ""))
    key = f"review_request:{appointment_id}"
    if wf.tool_ctx.kv.get(key):
        return None
    done = await wf.call_tool("complete_salon_visit", {"appointment_id": appointment_id})
    if done.status != "ok" or not isinstance(done.output, dict) or not done.output.get("phone"):
        return None
    ctx, v = wf.tool_ctx, done.output
    lang = contact_language(ctx, Contact(phone=v["phone"]), stored=v.get("language"))
    name, salon = _first(v.get("customer_name")), ctx.profile.name
    service, stylist = v.get("service", ""), v.get("stylist", "")
    link = str(ctx.profile.services.get("review_link", "")).strip()
    text = pick(
        lang,
        en=(
            f"Thank you for visiting {salon}, {name}! How was your {service} with "
            f"{stylist}? We'd love a quick review" + (f": {link}" if link else ".")
        ),
        hi=(
            f"{salon} आने के लिए धन्यवाद {name} जी! {stylist} के साथ आपकी {service} कैसी "
            "लगी? एक छोटा सा रिव्यू दीजिए" + (f": {link}" if link else "।")
        ),
        hinglish=(
            f"{salon} aane ke liye shukriya {name} ji! {stylist} ke saath aapka {service} "
            "kaisa laga? Ek chhota sa review de dijiye" + (f": {link}" if link else ".")
        ),
    )
    outcome = await wf.call_tool(
        "send_message",
        {
            "phone": v["phone"],
            "name": v.get("customer_name") or None,
            "text": text,
            "channel": v.get("channel") or None,
        },
    )
    ctx.kv.set(key, {"status": outcome.status, "approval_id": outcome.approval_id})
    return None


async def _has_tab(sheets: InMemorySheetsStore, name: str) -> bool:
    try:
        await sheets.headers(name)
    except KeyError:
        return False
    return True


def _seed_tab(sheets: InMemorySheetsStore, name: str, path: Path, headers: list[str]) -> None:
    if path.exists():
        sheets.load_csv(name, path)
    else:
        sheets.create_sheet(name, headers)


async def setup(registry: ConnectorRegistry, data_dir: Path) -> None:
    """Register in-memory stores unless real ones exist, and seed the ``customers`` tab.

    When several packs share one in-memory sheets store, the first pack registers it;
    this pack's missing tab is added to it here instead of being skipped.
    """
    if not registry.has_store("calendar"):
        registry.register_store("calendar", InMemoryCalendarStore())
    if not registry.has_store("sheets"):
        registry.register_store("sheets", InMemorySheetsStore())
    sheets = registry.store("sheets")
    if isinstance(sheets, InMemorySheetsStore) and not await _has_tab(sheets, CUSTOMERS):
        _seed_tab(sheets, CUSTOMERS, data_dir / f"{CUSTOMERS}.csv", CUSTOMER_HEADERS)


PACK = Pack(
    name="salon",
    title="Salon front desk",
    description="Stylist bookings with duration-aware slots, reminders, opt-in rebooking "
    "nudges and review requests for a salon, barbershop or spa.",
    persona=PERSONA,
    tools=TOOLS,
    workflows=(
        Workflow(
            name="booking",
            description="Services, prices, timings and booking with a stylist",
            trigger=on_message(
                keywords=[
                    "book",
                    "booking",
                    "appointment",
                    "slot",
                    "slots",
                    "haircut",
                    "hair cut",
                    "cut",
                    "beard",
                    "spa",
                    "facial",
                    "threading",
                    "colour",
                    "color",
                    "price",
                    "prices",
                    "rate",
                    "cancel",
                    "stylist",
                    "kitna",
                    "kitne",
                    "kab",
                    "time milega",
                    "baal",
                ],
                intents=["booking", "faq"],
                default=True,
            ),
            tools=(
                "find_salon_slots",
                "book_salon_appointment",
                "list_my_salon_bookings",
                "cancel_salon_booking",
                "escalate_to_owner",
            ),
            instructions=BOOKING_INSTRUCTIONS,
        ),
        Workflow(
            name="reminders",
            description="Day-before booking reminders at 18:00 in the customer's language "
            "(pre-approved: transactional reminders of the customer's own booking)",
            trigger=on_schedule("0 18 * * *"),
            tools=("send_message",),
            approval=ApprovalPolicy.auto("send_message"),
            handler=send_reminders,
        ),
        Workflow(
            name="rebooking",
            description="11:00 daily: owner-approved rebooking nudges to opted-in customers "
            "whose service interval has passed",
            trigger=on_schedule("0 11 * * *"),
            tools=("send_message",),
            handler=rebooking_nudges,
        ),
        Workflow(
            name="review_request",
            description="Ask for a review after a completed visit",
            trigger=on_event("visit.completed"),
            tools=("complete_salon_visit", "send_message"),
            handler=request_review,
        ),
    ),
    root=ROOT,
    setup=setup,
    required_stores=("calendar", "sheets"),
    languages=("en", "hi", "hinglish"),
    tags=("beauty", "appointments"),
)
