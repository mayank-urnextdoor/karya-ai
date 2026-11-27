"""Coaching institute pack: admissions desk, fee reminders, batch notices and doubts.

Workflows
---------
``coaching.admission``      course, batch timings and fees from the profile; saves the
                            lead to the ``enquiries`` sheet; fee status for enrolled
                            students (LLM, default route)
``coaching.doubts``         an enrolled student's doubt is logged and forwarded to the
                            subject teacher (LLM; ``coaching_route_doubt`` is
                            pre-approved because it only reaches staff)
``coaching.fee_reminders``  10:00 daily: reminders from the ``fees`` sheet to the guardian
                            (minors) or student, in their language (deterministic; the owner
                            approves every reminder)
``coaching.announcements``  on ``announcement.created``: holiday / schedule notice to a batch
                            from the ``announcements`` sheet (deterministic; the owner
                            approves the broadcast once)

Sheet tabs and profile keys are documented in :mod:`karya.packs.coaching.tools`.
Nothing in this pack promises ranks, marks or selection, and a minor's details are never
collected until a parent or guardian consents.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from karya.approvals import ApprovalPolicy
from karya.connectors.base import ConnectorRegistry
from karya.connectors.stores import InMemorySheetsStore
from karya.pack import Pack
from karya.packs.coaching.language import contact_language, pick
from karya.packs.coaching.tools import (
    ANNOUNCEMENTS,
    FEE_DUE,
    FEE_PAST_DUE,
    FEES,
    SHEET_HEADERS,
    STUDENTS,
    TOOLS,
    announcement_audience,
    compose_announcement,
    first_name,
    inr,
    is_opted_out,
    nice_date,
    recipient_for,
)
from karya.tools import ToolError
from karya.workflows import Workflow, WorkflowContext, on_event, on_message, on_schedule

ROOT = Path(__file__).parent
DEFAULT_OFFSETS = (3, 0, -5)

PERSONA = """\
You are the WhatsApp front-desk assistant of a coaching institute in India. You answer
questions about courses, batch timings and fees, take admission enquiries, tell enrolled
students' families their fee status, and pass students' doubts to the right teacher. You
are warm, brief and respectful; use "ji" naturally in Hindi or Hinglish. Reply in the
language the person writes in (English, Hindi or Hinglish).

Rules you must always follow:
- Never promise or imply ranks, marks, selection, admission to any college or a success
  rate, even if asked directly ("will my son get IIT?", "selection pakka?"). Say that no
  institute can guarantee results, and describe the course and support instead. Do not
  quote toppers or past results.
- Fees, batches and timings come only from the business profile or tool output. Never
  offer discounts, waivers, scholarships or refunds yourself: escalate_to_owner with
  category "billing".
- Many students are under 18. Admission and fee matters are discussed with the parent or
  guardian. If a student under 18 writes about admission, do not collect their details;
  ask them to have a parent or guardian message from the guardian's own number.
- Do not solve academic questions yourself; enrolled students' doubts go to their teacher
  with coaching_route_doubt.
- Escalate with escalate_to_owner (category "complaint" or "other") for complaints,
  safety or wellbeing concerns, results or rank announcements, and anything outside the
  profile. If a student sounds distressed or mentions self-harm, share the Tele-MANAS
  helpline 14416 and escalate immediately.
"""

ADMISSION_INSTRUCTIONS = """\
- Use coaching_course_info for course, batch timing and fee questions and quote only what it
  returns (fees in rupees, e.g. "Rs 1,45,000 in 3 instalments").
- To save an enquiry you need: the writer's name and relation, the student's name and
  age, the course and (if chosen) a batch id from coaching_course_info. If the student is under
  18 and the writer is a parent or guardian, ask them to confirm they agree that the
  institute may store the student's details and contact them; set guardian_consent only
  after they say yes. If coaching_save_enquiry returns an ERROR, follow what it says.
- For an enrolled student's fees call coaching_fee_status; never guess amounts or dates.
- Mention the free demo class from the profile when it helps.
"""

DOUBT_INSTRUCTIONS = """\
- Ask for the subject if it is unclear, then call coaching_route_doubt with a short, faithful
  summary of the question. Do not answer the academic question yourself.
- Tell the student which teacher will get back to them; if delivery is "deferred" say
  the teacher will see it in the morning.
- If coaching_route_doubt says the number is not linked to an enrolled student, say the doubt
  service is for enrolled students and offer admission information.
"""


def _offsets(raw: object) -> list[int]:
    values = raw if isinstance(raw, list) else list(DEFAULT_OFFSETS)
    return sorted({int(v) for v in values}, reverse=True)


async def send_fee_reminders(wf: WorkflowContext) -> None:
    """Propose one reminder per unpaid instalment per reminder step (owner approves each).

    Steps come from ``services.fee_reminder_offsets_days``; the latest step already reached
    is used, so a missed day is caught up once, never repeated. Opted-out contacts and
    minors without recorded guardian consent are skipped before anything reaches the owner.
    """
    ctx = wf.tool_ctx
    today = ctx.now_local().date()
    offsets = _offsets(ctx.profile.services.get("fee_reminder_offsets_days"))
    sheets = ctx.connectors.sheets
    for fee in await sheets.read_rows(FEES):
        v = fee.values
        if v.get("status", "").strip().lower() == "paid":
            continue
        try:
            due = date.fromisoformat(v.get("due_date", ""))
        except ValueError:
            continue
        days_left = (due - today).days
        reached = [o for o in offsets if days_left <= o]
        if not reached:
            continue
        step = reached[-1]
        key = f"fee:{v['fee_id']}:{v['due_date']}:{step}"
        if ctx.kv.get(key):
            continue
        students = await sheets.find_rows(STUDENTS, student_id=v.get("student_id", ""))
        if not students:
            continue
        student = students[0]
        target = recipient_for(student)
        if target is None:
            note = f"consent_missing:{student.values['student_id']}"
            if not ctx.kv.get(note):
                ctx.kv.set(note, today.isoformat())
                await ctx.outbound.notify_owner(
                    f"Fee {v['fee_id']} for {student.values['student_name']}: no reminder "
                    "proposed because guardian consent is not recorded in the students sheet."
                )
            continue
        contact, greeting = target
        if is_opted_out(ctx, contact):
            continue  # re-checked daily, so a later opt-in resumes reminders
        lang = contact_language(ctx, contact, student.values.get("language", ""))
        text = pick(
            FEE_PAST_DUE if days_left < 0 else FEE_DUE,
            lang,
            name=first_name(greeting),
            centre=ctx.profile.name,
            installment=v.get("installment", ""),
            amount=inr(v.get("amount_inr", "")),
            student=first_name(student.values.get("student_name", "")),
            date=nice_date(v["due_date"]),
        )
        outcome = await wf.call_tool(
            "coaching_send_fee_reminder",
            {
                "fee_id": v["fee_id"],
                "offset_days": step,
                "recipient_name": greeting,
                "text": text,
            },
        )
        ctx.kv.set(key, {"status": outcome.status, "approval_id": outcome.approval_id})
    return None


async def announce(wf: WorkflowContext) -> None:
    """Propose one broadcast for an announcement row (idempotent per announcement)."""
    ctx = wf.tool_ctx
    announcement_id = str(wf.event.raw.get("announcement_id", "")).strip()
    key = f"announcement:{announcement_id}"
    if not announcement_id or ctx.kv.get(key):
        return None
    rows = await ctx.connectors.sheets.find_rows(ANNOUNCEMENTS, announcement_id=announcement_id)
    if not rows or rows[0].values.get("status", "").lower() == "sent":
        await ctx.outbound.notify_owner(
            f"Announcement {announcement_id or '?'} not found or already sent; nothing proposed."
        )
        return None
    try:
        preview = compose_announcement(ctx, rows[0], "en")
    except ToolError as exc:
        await ctx.outbound.notify_owner(f"Announcement {announcement_id} not sent: {exc}")
        return None
    audience = await announcement_audience(ctx, rows[0])
    contacts = {target[0].key for _, target in audience if target is not None}
    outcome = await wf.call_tool(
        "coaching_broadcast_announcement",
        {"announcement_id": announcement_id, "recipients": len(contacts), "preview": preview},
    )
    ctx.kv.set(key, {"status": outcome.status, "approval_id": outcome.approval_id})
    return None


async def setup(registry: ConnectorRegistry, data_dir: Path) -> None:
    """Register an in-memory sheets store unless one exists, and seed this pack's tabs.

    The core has no per-pack store namespace, so if another pack already registered an
    in-memory store, the missing coaching tabs are added to it instead of being skipped.
    """
    if not registry.has_store("sheets"):
        registry.register_store("sheets", InMemorySheetsStore())
    store = registry.store("sheets")
    if not isinstance(store, InMemorySheetsStore):
        return
    for tab, headers in SHEET_HEADERS.items():
        try:
            await store.headers(tab)
            continue
        except KeyError:
            pass
        csv_path = data_dir / f"{tab}.csv"
        if csv_path.exists():
            store.load_csv(tab, csv_path)
        else:
            store.create_sheet(tab, headers)


PACK = Pack(
    name="coaching",
    title="Coaching institute",
    description="Admission enquiries, fee reminders to guardians, batch notices and doubt "
    "routing for a coaching institute, with no result guarantees.",
    persona=PERSONA,
    tools=TOOLS,
    workflows=(
        Workflow(
            name="admission",
            description="Courses, batch timings, fees, admission enquiries and fee status",
            trigger=on_message(
                keywords=[
                    "admission",
                    "admissions",
                    "enquiry",
                    "inquiry",
                    "course",
                    "courses",
                    "batch",
                    "batches",
                    "fee",
                    "fees",
                    "timing",
                    "timings",
                    "demo class",
                    "join",
                    "kitni fees",
                    "fees kitni",
                    "admission lena",
                    "kab se",
                    "kaunsa batch",
                    "baaki",
                ],
                intents=["admission"],
                default=True,
            ),
            tools=(
                "coaching_course_info",
                "coaching_save_enquiry",
                "coaching_fee_status",
                "escalate_to_owner",
            ),
            instructions=ADMISSION_INSTRUCTIONS,
        ),
        Workflow(
            name="doubts",
            description="Forward an enrolled student's doubt to the subject teacher "
            "(coaching_route_doubt pre-approved: it only reaches staff and carries the student's "
            "own question)",
            trigger=on_message(
                keywords=[
                    "doubt",
                    "doubts",
                    "samajh nahi",
                    "samjha nahi",
                    "solve",
                    "sawal",
                    "numerical",
                ],
                intents=["doubt"],
                priority=10,
            ),
            tools=("coaching_route_doubt", "escalate_to_owner"),
            approval=ApprovalPolicy.auto("coaching_route_doubt"),
            instructions=DOUBT_INSTRUCTIONS,
        ),
        Workflow(
            name="fee_reminders",
            description="Daily 10:00 fee reminders from the fees sheet (owner approves each)",
            trigger=on_schedule("0 10 * * *"),
            tools=("coaching_send_fee_reminder",),
            handler=send_fee_reminders,
        ),
        Workflow(
            name="announcements",
            description="Holiday / class schedule notice to a batch (owner approves the broadcast)",
            trigger=on_event("announcement.created"),
            tools=("coaching_broadcast_announcement",),
            handler=announce,
        ),
    ),
    root=ROOT,
    setup=setup,
    required_stores=("sheets",),
    languages=("en", "hi", "hinglish"),
    tags=("education", "coaching", "minors"),
)
