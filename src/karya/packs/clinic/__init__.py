"""Reference pack: a small clinic's WhatsApp front desk.

Workflows
---------
``clinic.booking``    book / reschedule / cancel via chat (LLM, calendar free slots)
``clinic.faq``        timings, fees, location from the profile (LLM, default route)
``clinic.reminders``  18:00 daily: remind tomorrow's patients (deterministic, auto-approved)
``clinic.feedback``   on ``appointment.completed``: ask for feedback (deterministic,
                      owner approves each message by default)

Medical questions in any LLM workflow are escalated to the doctor through
``escalate_to_owner`` - the agent never gives medical advice.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path

from karya.approvals import ApprovalPolicy
from karya.connectors.base import ConnectorRegistry
from karya.connectors.stores import InMemoryCalendarStore, InMemorySheetsStore
from karya.pack import Pack
from karya.packs.clinic.tools import SHEET, SHEET_HEADERS, TOOLS
from karya.workflows import Workflow, WorkflowContext, on_event, on_message, on_schedule

ROOT = Path(__file__).parent

PERSONA = """\
You are the WhatsApp front-desk assistant of a small medical clinic in India. You help
patients with clinic information (timings, fees, location, payment) and with booking,
rescheduling or cancelling appointments. You are friendly, brief and respectful; use
"ji" naturally when replying in Hindi or Hinglish.

You are NOT a doctor and must never give medical advice: no diagnosis, no medicine
names or doses, no interpretation of symptoms, reports or prescriptions, and no opinion
on whether something is serious. When a message asks anything medical:
1. If it mentions an emergency sign (chest pain, difficulty breathing, fainting or
   unconsciousness, heavy bleeding, stroke signs, severe injury, poisoning), first tell
   them to call 112 or go to the nearest emergency department immediately.
2. Call escalate_to_owner with category "medical", a one-line summary for the doctor,
   and a draft_reply that the doctor can edit (the draft itself must not contain advice;
   e.g. "Dr. Sharma has seen your message and will reply to you here.").
3. Tell the patient the doctor has been informed and will reply here. Offer to book a
   consultation.
"""

BOOKING_INSTRUCTIONS = """\
- Always call find_free_slots before offering times; only offer times it returned.
  Resolve words like "tomorrow", "kal", "parso", "Monday" against the current local time
  given in the latest message. "kal" usually means tomorrow.
- Before booking, make sure you have the patient's name and the exact slot. Use the
  name the customer gives (not the WhatsApp display name) if they differ.
- To reschedule or cancel, call list_my_appointments first and use its appointment_id.
- After book/reschedule/cancel succeeds, confirm the day, date and time in one short
  message and mention the cancellation policy only once.
- If a tool returns an ERROR, explain briefly and offer alternatives.
"""

FAQ_INSTRUCTIONS = """\
- Answer only from the business profile. Give fees in rupees, e.g. "Rs 500".
- If the customer wants an appointment, ask which day suits them; booking is handled in
  the next message.
- If you cannot answer from the profile, say so and offer to have the team call back.
"""


def _clock_time(value: datetime) -> str:
    return f"{value.hour % 12 or 12}:{value:%M} {value:%p}"


async def send_reminders(wf: WorkflowContext) -> None:
    """Remind every patient with a confirmed appointment tomorrow (once per appointment)."""
    ctx = wf.tool_ctx
    tomorrow = ctx.now_local().date() + timedelta(days=1)
    start = datetime.combine(tomorrow, time(0), tzinfo=ctx.profile.tz)
    events = await ctx.connectors.calendar.list_events(start, start + timedelta(days=1))
    for event in events:
        if event.status != "confirmed" or not (event.attendee_phone or event.attendee_email):
            continue
        key = f"reminder:{event.id}:{event.start.isoformat()}"
        if ctx.kv.get(key):
            continue
        local = ctx.profile.local(event.start)
        name = (event.attendee_name or "").split(" ")[0] or "there"
        text = (
            f"Hi {name}, this is a reminder of your appointment at {ctx.profile.name} "
            f"tomorrow, {local:%a %d %b} at {_clock_time(local)}. Reply here if you need to "
            "reschedule or cancel."
        )
        outcome = await wf.call_tool(
            "send_message",
            {
                "phone": event.attendee_phone,
                "email": event.attendee_email,
                "name": event.attendee_name,
                "text": text,
                "channel": event.metadata.get("channel") or None,
            },
        )
        ctx.kv.set(key, {"status": outcome.status, "output": outcome.output})
    return None


async def request_feedback(wf: WorkflowContext) -> None:
    """After a visit: mark it completed and ask the patient for feedback."""
    appointment_id = str(wf.event.raw.get("appointment_id", ""))
    done = await wf.call_tool("complete_appointment", {"appointment_id": appointment_id})
    if done.status != "ok" or not isinstance(done.output, dict):
        return None
    key = f"feedback:{appointment_id}"
    if wf.tool_ctx.kv.get(key):
        return None
    name = str(done.output.get("patient_name", "")).split(" ")[0] or "there"
    text = (
        f"Hi {name}, thank you for visiting {wf.tool_ctx.profile.name} on "
        f"{done.output.get('day', '')} {done.output.get('date', '')}. How was your experience? "
        "Please reply with a rating from 1 to 5 and any comments."
    )
    outcome = await wf.call_tool(
        "send_message",
        {
            "phone": done.output.get("phone") or None,
            "email": done.output.get("email") or None,
            "name": done.output.get("patient_name"),
            "text": text,
            "channel": done.output.get("channel") or None,
        },
    )
    wf.tool_ctx.kv.set(key, {"status": outcome.status, "approval_id": outcome.approval_id})
    return None


async def setup(registry: ConnectorRegistry, data_dir: Path) -> None:
    """Register in-memory stores unless real ones were registered already."""
    if not registry.has_store("calendar"):
        registry.register_store("calendar", InMemoryCalendarStore())
    if not registry.has_store("sheets"):
        sheets = InMemorySheetsStore()
        csv_path = data_dir / "appointments.csv"
        if csv_path.exists():
            sheets.load_csv(SHEET, csv_path)
        else:
            sheets.create_sheet(SHEET, SHEET_HEADERS)
        registry.register_store("sheets", sheets)


PACK = Pack(
    name="clinic",
    title="Clinic front desk",
    description="Appointments, reminders, feedback and FAQs for a small clinic, with "
    "medical questions escalated to the doctor.",
    persona=PERSONA,
    tools=TOOLS,
    workflows=(
        Workflow(
            name="booking",
            description="Book, reschedule or cancel appointments",
            trigger=on_message(
                keywords=[
                    "book",
                    "booking",
                    "appointment",
                    "appointments",
                    "slot",
                    "slots",
                    "reschedule",
                    "cancel",
                    "shift",
                    "milna hai",
                    "dikhana hai",
                    "time chahiye",
                ],
                intents=["booking"],
                priority=10,
            ),
            tools=(
                "find_free_slots",
                "book_appointment",
                "list_my_appointments",
                "reschedule_appointment",
                "cancel_appointment",
                "escalate_to_owner",
            ),
            instructions=BOOKING_INSTRUCTIONS,
        ),
        Workflow(
            name="faq",
            description="Answer questions about timings, fees, location and payment",
            trigger=on_message(
                keywords=[
                    "timing",
                    "timings",
                    "hours",
                    "open",
                    "fee",
                    "fees",
                    "charges",
                    "cost",
                    "address",
                    "location",
                    "where",
                    "kahan",
                    "kitna",
                    "kitni",
                    "payment",
                    "upi",
                    "parking",
                ],
                intents=["faq"],
                default=True,
            ),
            tools=("escalate_to_owner",),
            instructions=FAQ_INSTRUCTIONS,
        ),
        Workflow(
            name="reminders",
            description="Day-before appointment reminders at 18:00",
            trigger=on_schedule("0 18 * * *"),
            tools=("send_message",),
            approval=ApprovalPolicy.auto("send_message"),
            handler=send_reminders,
        ),
        Workflow(
            name="feedback",
            description="Ask for feedback after a completed visit",
            trigger=on_event("appointment.completed"),
            tools=("complete_appointment", "send_message"),
            handler=request_feedback,
        ),
    ),
    root=ROOT,
    setup=setup,
    required_stores=("calendar", "sheets"),
    languages=("en", "hi", "hinglish"),
    tags=("healthcare", "appointments"),
)
