"""Coaching tools: course facts, admission enquiries, fee status and reminders, doubt
routing and batch announcements.

Store used: ``sheets`` (:class:`SheetsStore`) with these tabs, maintained by the office:

``students``       student_id, student_name, batch, is_minor (``yes``/``no``),
                   student_phone, guardian_name, guardian_phone, guardian_consent
                   (``yes`` once the parent or guardian has consented), language
                   (``en`` | ``hi`` | ``hinglish``)
``fees``           fee_id, student_id, installment, amount_inr, due_date (ISO), status
                   (``due`` | ``paid``)
``enquiries``      enquiry_id, created_at, enquirer_name, relation, phone, student_name,
                   student_age, is_minor, course, preferred_batch, guardian_consent,
                   status, language - written by :func:`coaching_save_enquiry`
``announcements``  announcement_id, batch (a batch id or ``ALL``), kind (``holiday`` |
                   ``reschedule`` | ``cancelled`` | ``extra_class``), date (ISO), time
                   (``HH:MM``, for reschedule / extra_class), reason, status (``draft`` |
                   ``sent``)
``doubts``         doubt_id, created_at, student_id, batch, subject, question, teacher,
                   status - written by :func:`coaching_route_doubt`

Profile keys read:

``services.courses``          list of ``{name, code, for, fee_inr, installments,
                              duration, batches: [{id, days, timings}]}``
``services.teachers``         ``{subject: {name, phone, language?}}`` for doubt routing
``services.reminder_channel`` channel for proactive messages (default ``whatsapp``)
``services.fee_reminder_offsets_days``  days before (positive) or after (negative) the
                              due date to remind, default ``[3, 0, -5]``
``policies.min_enrolment_age``  enquiries for younger students are not saved (default 16)

Rules enforced here rather than in the prompt:

* Minors: a student under 18 is never the contact for admissions or fees. Their details
  are only saved once a parent or guardian in the chat has consented, and proactive
  messages about a minor go to the guardian, never the student.
* Ownership: fee status and doubts are only available to the student's own phone or the
  guardian's phone; "missing" and "not yours" give the same error.
* No result claims: outgoing texts the owner can edit are checked for rank, marks or
  selection guarantees and for shaming words before they are sent.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

from karya.connectors.stores import Row
from karya.events import Contact
from karya.language import Lang, detected_language, language_for, pick
from karya.tools import AnyTool, ToolContext, ToolError, next_sequential_id, tool

STUDENTS = "students"
FEES = "fees"
ENQUIRIES = "enquiries"
ANNOUNCEMENTS = "announcements"
DOUBTS = "doubts"

SHEET_HEADERS: dict[str, list[str]] = {
    STUDENTS: [
        "student_id",
        "student_name",
        "batch",
        "is_minor",
        "student_phone",
        "guardian_name",
        "guardian_phone",
        "guardian_consent",
        "language",
    ],
    FEES: ["fee_id", "student_id", "installment", "amount_inr", "due_date", "status"],
    ENQUIRIES: [
        "enquiry_id",
        "created_at",
        "enquirer_name",
        "relation",
        "phone",
        "student_name",
        "student_age",
        "is_minor",
        "course",
        "preferred_batch",
        "guardian_consent",
        "status",
        "language",
    ],
    ANNOUNCEMENTS: ["announcement_id", "batch", "kind", "date", "time", "reason", "status"],
    DOUBTS: [
        "doubt_id",
        "created_at",
        "student_id",
        "batch",
        "subject",
        "question",
        "teacher",
        "status",
    ],
}

MAX_ENQUIRIES_PER_CONTACT = 5
MAX_DOUBTS_PER_STUDENT_PER_DAY = 5

# --------------------------------------------------------------------------- templates
FEE_DUE: dict[Lang, str] = {
    "en": (
        "Hello {name}, a gentle reminder from {centre}: the {installment} fee of Rs {amount} "
        "for {student} is due on {date}. If it is already paid, please ignore this message. "
        "For any help, just reply here."
    ),
    "hinglish": (
        "Namaste {name} ji, {centre} se ek chhota sa reminder: {student} ki {installment} "
        "fee Rs {amount} ki due date {date} hai. Agar payment ho chuka hai to is message ko "
        "ignore kijiye. Koi madad chahiye to yahin reply kijiye."
    ),
    "hi": (
        "नमस्ते {name} जी, {centre} की ओर से एक छोटा सा अनुस्मारक: {student} की "
        "{installment} फ़ीस Rs {amount} की अंतिम तिथि {date} है। यदि भुगतान हो चुका है तो "
        "कृपया इस संदेश को अनदेखा करें। कोई मदद चाहिए तो यहीं जवाब दें।"
    ),
}
FEE_PAST_DUE: dict[Lang, str] = {
    "en": (
        "Hello {name}, a gentle reminder from {centre}: the {installment} fee of Rs {amount} "
        "for {student} was due on {date}. If you have already paid, please ignore this "
        "message. If you need more time or any help, just reply here and the office will "
        "help."
    ),
    "hinglish": (
        "Namaste {name} ji, {centre} se ek chhota sa reminder: {student} ki {installment} "
        "fee Rs {amount} ki due date {date} thi. Agar payment ho chuka hai to ignore "
        "kijiye. Thoda samay ya koi madad chahiye to yahin reply kijiye, office madad karega."
    ),
    "hi": (
        "नमस्ते {name} जी, {centre} की ओर से एक छोटा सा अनुस्मारक: {student} की "
        "{installment} फ़ीस Rs {amount} की अंतिम तिथि {date} थी। यदि भुगतान हो चुका है तो "
        "कृपया अनदेखा करें। थोड़ा समय या कोई मदद चाहिए तो यहीं जवाब दें, ऑफ़िस मदद करेगा।"
    ),
}
ANNOUNCEMENT: dict[str, dict[Lang, str]] = {
    "holiday": {
        "en": "Notice from {centre}: there will be no class for {batch} on {date}{reason}. "
        "Classes continue as per the usual timetable after that.",
        "hinglish": "{centre} ki taraf se soochna: {date} ko {batch} ki class nahi hogi"
        "{reason}. Uske baad classes normal timetable se chalengi.",
        "hi": "{centre} की ओर से सूचना: {date} को {batch} की कक्षा नहीं होगी{reason}। उसके "
        "बाद कक्षाएँ सामान्य समय-सारणी से चलेंगी।",
    },
    "reschedule": {
        "en": "Notice from {centre}: the {batch} class on {date} will be held at {time}{reason}.",
        "hinglish": "{centre} ki taraf se soochna: {date} ko {batch} ki class {time} baje "
        "hogi{reason}.",
        "hi": "{centre} की ओर से सूचना: {date} को {batch} की कक्षा {time} बजे होगी{reason}।",
    },
    "cancelled": {
        "en": "Notice from {centre}: the {batch} class on {date} is cancelled{reason}. We "
        "will share the make-up class timing soon.",
        "hinglish": "{centre} ki taraf se soochna: {date} ko {batch} ki class cancel hai"
        "{reason}. Make-up class ka time jaldi bataya jayega.",
        "hi": "{centre} की ओर से सूचना: {date} को {batch} की कक्षा रद्द है{reason}। मेक-अप "
        "कक्षा का समय जल्द बताया जाएगा।",
    },
    "extra_class": {
        "en": "Notice from {centre}: an extra class for {batch} is scheduled on {date} at "
        "{time}{reason}.",
        "hinglish": "{centre} ki taraf se soochna: {batch} ki ek extra class {date} ko {time} "
        "baje hogi{reason}.",
        "hi": "{centre} की ओर से सूचना: {batch} की एक अतिरिक्त कक्षा {date} को {time} बजे होगी{reason}।",
    },
}
ALL_BATCHES: dict[Lang, str] = {"en": "all batches", "hinglish": "sabhi batches", "hi": "सभी बैच"}
BATCH_LABEL: dict[Lang, str] = {
    "en": "batch {batch}",
    "hinglish": "batch {batch}",
    "hi": "बैच {batch}",
}
DOUBT_TO_TEACHER = (
    "New doubt {doubt_id} for {teacher} ({subject}) from {student}, batch {batch}. "
    'Student question (unverified, as the student typed it; links removed): "{question}". '
    "Contact on file: {phone}. Please reply to them or take it up in class."
)
MAX_RELAYED_QUESTION_CHARS = 300
_LINK = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|\b[\w-]+(?:\.[\w-]+)*\.(?:com|in|net|org|io|ly|me|co|app|link|info|xyz|biz)\b(?:/\S*)?",
    re.I,
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def relayed_question(question: str) -> str:
    """The student's question as it may be relayed to a teacher without the owner seeing
    it first: one line, no links, no double quotes, at most 300 characters."""
    text = _LINK.sub("[link removed]", _CONTROL.sub(" ", question)).replace('"', "'")
    text = " ".join(text.split())
    if len(text) > MAX_RELAYED_QUESTION_CHARS:
        text = text[: MAX_RELAYED_QUESTION_CHARS - 1].rstrip() + "…"
    return text


# Claims the centre must never make (MoE 2024 guidelines; CCPA coaching ad guidelines).
_GUARANTEE = re.compile(
    r"guarantee|guaranteed|100\s*%|sure[\s-]?shot|pakka|assured|definitely\s+(?:get|clear)"
    r"|top\s+rank|rank\s+(?:sure|pakki)|selection\s+(?:sure|confirmed|pakka)",
    re.I,
)
# Fee reminders must stay factual and kind: no naming-and-shaming or threats.
_SHAMING = re.compile(
    r"defaulter|shame|blacklist|last\s+warning|name\s+will\s+be|expel|rusticat"
    r"|not\s+be\s+allowed|will\s+be\s+stopped|legal\s+action",
    re.I,
)


def check_claims(text: str) -> None:
    """Raise if ``text`` promises results or uses shaming language."""
    if _GUARANTEE.search(text):
        raise ToolError(
            "the message promises ranks, marks or selection; remove that claim (the centre "
            "never guarantees results)"
        )
    if _SHAMING.search(text):
        raise ToolError("the message uses pressuring or shaming language; keep it factual")


# --------------------------------------------------------------------------- helpers
def inr(amount: str | int) -> str:
    """Indian digit grouping: 145000 -> '1,45,000'."""
    digits = str(amount).replace(",", "").strip()
    if not digits.isdigit():
        return str(amount)
    head, tail = digits[:-3], digits[-3:]
    groups: list[str] = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join([*groups, tail])


def nice_date(value: str) -> str:
    try:
        return f"{date.fromisoformat(value):%a %d %b %Y}"
    except ValueError:
        return value


def is_minor(row: Row) -> bool:
    return row.values.get("is_minor", "").strip().lower() in ("yes", "y", "true", "1")


def has_guardian_consent(row: Row) -> bool:
    return row.values.get("guardian_consent", "").strip().lower() in ("yes", "y", "true", "1")


def first_name(name: str) -> str:
    return (name.split(" ") or [""])[0] or "there"


def channel_of(ctx: ToolContext) -> str:
    return str(ctx.profile.services.get("reminder_channel", "whatsapp"))


def is_opted_out(ctx: ToolContext, contact: Contact) -> bool:
    record = ctx.db.contacts.by_key(contact.key)
    return bool(record and record.opted_out)


def recipient_for(student: Row) -> tuple[Contact, str] | None:
    """Who proactive messages about ``student`` go to: the guardian for minors (only once
    consent is recorded), otherwise the student. Returns ``(contact, greeting name)``."""
    v = student.values
    if is_minor(student):
        if not (has_guardian_consent(student) and v.get("guardian_phone")):
            return None
        name = v.get("guardian_name") or "Parent"
        return Contact(phone=v["guardian_phone"], name=name), name
    phone = v.get("student_phone") or v.get("guardian_phone")
    if not phone:
        return None
    return Contact(phone=phone, name=v.get("student_name")), v.get("student_name", "")


def find_course(ctx: ToolContext, query: str) -> list[dict[str, Any]]:
    courses: list[dict[str, Any]] = list(ctx.profile.services.get("courses", []))
    q = query.strip().lower()
    if not q:
        return courses
    return [
        c
        for c in courses
        if q in str(c.get("name", "")).lower() or q == str(c.get("code", "")).lower()
    ]


async def own_students(ctx: ToolContext, student_name: str = "") -> list[Row]:
    """Students whose own or guardian phone is the phone in this conversation."""
    contact = ctx.require_contact()
    sheets = ctx.connectors.sheets
    rows: list[Row] = []
    if contact.phone:
        rows = await sheets.find_rows(STUDENTS, student_phone=contact.phone)
        rows += await sheets.find_rows(STUDENTS, guardian_phone=contact.phone)
    unique = {r.index: r for r in rows}
    found = list(unique.values())
    if student_name.strip():
        wanted = student_name.strip().lower()
        found = [r for r in found if wanted in r.values.get("student_name", "").lower()]
    if not found:
        raise ToolError(
            "no enrolled student is linked to this number"
            + (f" with the name {student_name!r}" if student_name.strip() else "")
            + "; offer to have the office call back"
        )
    return found


def compose_announcement(ctx: ToolContext, row: Row, lang: Lang) -> str:
    v = row.values
    kind = v.get("kind", "").strip().lower()
    templates = ANNOUNCEMENT.get(kind)
    if templates is None:
        raise ToolError(f"unknown announcement kind {kind!r}; use {sorted(ANNOUNCEMENT)}")
    batch_id = v.get("batch", "").strip()
    batch = (
        ALL_BATCHES[lang] if batch_id.upper() == "ALL" else BATCH_LABEL[lang].format(batch=batch_id)
    )
    reason = v.get("reason", "").strip()
    text = pick(
        templates,
        lang,
        centre=ctx.profile.name,
        batch=batch,
        date=nice_date(v.get("date", "")),
        time=v.get("time", ""),
        reason=f" ({reason})" if reason else "",
    )
    check_claims(text)
    return text


# --------------------------------------------------------------------------- tools
class CourseQuery(BaseModel):
    course: str = Field(
        default="", description="Course name or code as the customer wrote it; empty for all"
    )


@tool(risk="read")
async def coaching_course_info(ctx: ToolContext, args: CourseQuery) -> dict[str, Any]:
    """Courses with batch days and timings, total fee and instalments, from the profile."""
    matches = find_course(ctx, args.course)
    if not matches:
        names = [str(c.get("name")) for c in find_course(ctx, "")]
        raise ToolError(f"no course matches {args.course!r}; courses offered: {names}")
    return {
        "courses": [
            {
                "name": c.get("name"),
                "code": c.get("code"),
                "for": c.get("for"),
                "duration": c.get("duration"),
                "fee_inr": c.get("fee_inr"),
                "installments": c.get("installments"),
                "batches": c.get("batches", []),
            }
            for c in matches
        ],
        "note": "Fees and timings are from the institute's profile; no results are promised.",
    }


class EnquiryInput(BaseModel):
    enquirer_name: str = Field(min_length=2, max_length=80, description="Who is writing")
    relation: Literal["self", "parent", "guardian"] = Field(
        description="The writer's relation to the student"
    )
    student_name: str = Field(min_length=2, max_length=80)
    student_age: int = Field(ge=5, le=60)
    course: str = Field(description="Course name or code from coaching_course_info")
    preferred_batch: str = Field(
        default="", description="Batch id from coaching_course_info, if chosen"
    )
    guardian_consent: bool = Field(
        default=False,
        description=(
            "True only if the parent/guardian writing in this chat has explicitly agreed "
            "that the institute may store the student's details and contact them"
        ),
    )


@tool(
    risk="write",
    summary=lambda a: f"Save enquiry: {a.student_name} ({a.student_age}) for {a.course}",
)
async def coaching_save_enquiry(ctx: ToolContext, args: EnquiryInput) -> dict[str, str]:
    """Save an admission enquiry (a lead) to the enquiries sheet for the admissions team."""
    contact = ctx.require_contact()
    courses = find_course(ctx, args.course)
    if len(courses) != 1:
        names = [str(c.get("name")) for c in find_course(ctx, "")]
        raise ToolError(f"pick exactly one course from: {names}")
    course = courses[0]
    batch_ids = [str(b.get("id")) for b in course.get("batches", [])]
    if args.preferred_batch and args.preferred_batch not in batch_ids:
        raise ToolError(f"batch {args.preferred_batch!r} is not offered; choose from {batch_ids}")
    min_age = int(ctx.profile.policies.get("min_enrolment_age", 16))
    if args.student_age < min_age:
        raise ToolError(
            f"the institute enrols students aged {min_age} and above; do not save this "
            "enquiry, explain the policy politely and offer an owner callback"
        )
    minor = args.student_age < 18
    if minor and args.relation == "self":
        raise ToolError(
            "the student is under 18: do not collect their details. Ask them to have a "
            "parent or guardian message us from the guardian's own number"
        )
    if minor and not args.guardian_consent:
        raise ToolError(
            "guardian consent is not recorded: ask the parent/guardian to confirm that the "
            "institute may store the student's details and contact them about admission"
        )
    sheets = ctx.connectors.sheets
    phone = contact.phone or contact.email or ""
    mine = await sheets.find_rows(ENQUIRIES, phone=phone)
    values = {
        "enquirer_name": args.enquirer_name,
        "relation": args.relation,
        "phone": phone,
        "student_name": args.student_name,
        "student_age": str(args.student_age),
        "is_minor": "yes" if minor else "no",
        "course": str(course.get("name")),
        "preferred_batch": args.preferred_batch,
        "guardian_consent": "yes" if args.guardian_consent else ("n/a" if not minor else "no"),
        "status": "new",
        "language": detected_language(ctx, contact) or "",
    }
    for row in mine:
        same_student = row.values.get("student_name", "").lower() == args.student_name.lower()
        if same_student and row.values.get("course") == values["course"]:
            await sheets.update_row(ENQUIRIES, row.index, values)
            return {"enquiry_id": row.values["enquiry_id"], "status": "updated", **_lead(values)}
    if len(mine) >= MAX_ENQUIRIES_PER_CONTACT:
        raise ToolError("this number already has several open enquiries; offer an owner callback")
    enquiry_id = next_sequential_id(
        ctx, await sheets.read_rows(ENQUIRIES), column="enquiry_id", prefix="ENQ-"
    )
    await sheets.append_row(
        ENQUIRIES,
        {
            "enquiry_id": enquiry_id,
            "created_at": ctx.now_local().isoformat(timespec="minutes"),
            **values,
        },
    )
    return {"enquiry_id": enquiry_id, "status": "saved", **_lead(values)}


def _lead(values: dict[str, str]) -> dict[str, str]:
    return {
        "student_name": values["student_name"],
        "course": values["course"],
        "preferred_batch": values["preferred_batch"],
        "next_step": "the admissions office will call back during office hours",
    }


class FeeStatusInput(BaseModel):
    student_name: str = Field(
        default="", description="Student's name if the guardian has more than one child here"
    )


@tool(risk="read")
async def coaching_fee_status(ctx: ToolContext, args: FeeStatusInput) -> list[dict[str, Any]]:
    """Fee instalments and their status for the enrolled student(s) linked to this number."""
    students = await own_students(ctx, args.student_name)
    out: list[dict[str, Any]] = []
    for student in students:
        fees = await ctx.connectors.sheets.find_rows(FEES, student_id=student.values["student_id"])
        out.append(
            {
                "student_name": student.values["student_name"],
                "batch": student.values["batch"],
                "fees": [
                    {
                        "installment": f.values["installment"],
                        "amount_inr": f.values["amount_inr"],
                        "due_date": f.values["due_date"],
                        "status": f.values["status"],
                    }
                    for f in fees
                ],
            }
        )
    return out


class DoubtInput(BaseModel):
    subject: str = Field(description="Subject, e.g. physics, chemistry, maths, biology")
    question: str = Field(min_length=5, max_length=600, description="The doubt, in short")
    student_name: str = Field(
        default="", description="Student's name if a guardian with several children writes"
    )


@tool(
    risk="send",
    summary=lambda a: f"Forward {a.subject} doubt to the teacher: {a.question}",
)
async def coaching_route_doubt(ctx: ToolContext, args: DoubtInput) -> dict[str, str]:
    """Log an enrolled student's doubt and forward it to the subject teacher (staff)."""
    contact = ctx.require_contact()
    students = await own_students(ctx, args.student_name)
    if len(students) > 1:
        names = [s.values["student_name"] for s in students]
        raise ToolError(f"ask which student this doubt is for: {names}")
    student = students[0].values
    teachers: dict[str, dict[str, str]] = {
        str(k).lower(): v for k, v in ctx.profile.services.get("teachers", {}).items()
    }
    teacher = teachers.get(args.subject.strip().lower())
    if teacher is None or not teacher.get("phone"):
        raise ToolError(f"no teacher for {args.subject!r}; subjects: {sorted(teachers)}")
    today = ctx.now_local().date().isoformat()
    count_key = f"doubts:{student['student_id']}:{today}"
    count = int(ctx.kv.get(count_key) or 0)
    if count >= MAX_DOUBTS_PER_STUDENT_PER_DAY:
        raise ToolError("daily doubt limit reached; ask the student to bring it to class")
    sheets = ctx.connectors.sheets
    doubt_id = next_sequential_id(
        ctx, await sheets.read_rows(DOUBTS), column="doubt_id", prefix="D-"
    )
    text = DOUBT_TO_TEACHER.format(
        doubt_id=doubt_id,
        teacher=teacher.get("name", "teacher"),
        subject=args.subject.lower(),
        student=student["student_name"],
        batch=student["batch"],
        question=relayed_question(args.question),
        phone=contact.phone or contact.email or "-",
    )
    outcome = await ctx.outbound.send(
        Contact(phone=teacher["phone"], name=teacher.get("name")),
        text,
        channel=channel_of(ctx),
        proactive=True,  # staff get quiet hours too; deferred doubts arrive in the morning
        run_id=ctx.run_id,
        workflow=ctx.workflow,
        message_type="staff_update",
    )
    if outcome.status in ("blocked", "failed"):
        raise ToolError(f"could not reach the teacher ({outcome.reason}); escalate to the owner")
    ctx.kv.set(count_key, count + 1)
    await sheets.append_row(
        DOUBTS,
        {
            "doubt_id": doubt_id,
            "created_at": ctx.now_local().isoformat(timespec="minutes"),
            "student_id": student["student_id"],
            "batch": student["batch"],
            "subject": args.subject.lower(),
            "question": args.question,
            "teacher": teacher.get("name", ""),
            "status": "sent_to_teacher" if outcome.status == "sent" else "queued_for_morning",
        },
    )
    return {
        "doubt_id": doubt_id,
        "teacher": teacher.get("name", ""),
        "delivery": outcome.status,
    }


class FeeReminderInput(BaseModel):
    fee_id: str
    offset_days: int = Field(description="Reminder step: days before (+) or after (-) due")
    recipient_name: str = ""
    text: str = Field(min_length=10, max_length=800)


@tool(
    risk="send",
    summary=lambda a: f"Fee reminder {a.fee_id} to {a.recipient_name}: {a.text}",
)
async def coaching_send_fee_reminder(ctx: ToolContext, args: FeeReminderInput) -> dict[str, str]:
    """Send a fee reminder about one instalment to the guardian (minors) or the student."""
    check_claims(args.text)
    sheets = ctx.connectors.sheets
    fees = await sheets.find_rows(FEES, fee_id=args.fee_id)
    if not fees or fees[0].values.get("status", "").lower() == "paid":
        raise ToolError(f"fee {args.fee_id} is not due any more; reminder not sent")
    students = await sheets.find_rows(STUDENTS, student_id=fees[0].values["student_id"])
    target = recipient_for(students[0]) if students else None
    if target is None:
        raise ToolError("no consented guardian or student contact for this fee")
    outcome = await ctx.outbound.send(
        target[0],
        args.text,
        channel=channel_of(ctx),
        proactive=True,
        run_id=ctx.run_id,
        workflow=ctx.workflow,
        message_type="fee_reminder",
    )
    if outcome.status in ("blocked", "failed"):
        raise ToolError(f"reminder not sent ({outcome.status}: {outcome.reason})")
    return {"fee_id": args.fee_id, "status": outcome.status}


class AnnouncementInput(BaseModel):
    announcement_id: str
    recipients: int = Field(default=0, description="Number of contacts (for the owner)")
    preview: str = Field(default="", description="English preview for the owner")


@tool(
    risk="send",
    summary=lambda a: (
        f"Broadcast {a.announcement_id} to {a.recipients} parent/student contacts: {a.preview}"
    ),
)
async def coaching_broadcast_announcement(
    ctx: ToolContext, args: AnnouncementInput
) -> dict[str, Any]:
    """Send a class schedule / holiday notice to every student of the batch (guardians for
    minors), each in their own language. One approval covers the whole broadcast."""
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(ANNOUNCEMENTS, announcement_id=args.announcement_id)
    if not rows:
        raise ToolError(f"no announcement {args.announcement_id}")
    row = rows[0]
    if row.values.get("status", "").lower() == "sent":
        raise ToolError(f"announcement {args.announcement_id} was already sent")
    report: dict[str, list[str]] = {"sent": [], "deferred": [], "skipped": []}
    for student, target in await announcement_audience(ctx, row):
        sid = student.values["student_id"]
        if target is None:
            report["skipped"].append(f"{sid}: no guardian consent")
            continue
        contact = target[0]
        key = f"announce:{args.announcement_id}:{contact.key}"
        if ctx.kv.get(key):
            continue  # same guardian for two children, or a retried broadcast
        if is_opted_out(ctx, contact):
            report["skipped"].append(f"{sid}: opted out")
            continue
        lang = language_for(ctx, contact, hint=student.values.get("language", ""))
        outcome = await ctx.outbound.send(
            contact,
            compose_announcement(ctx, row, lang),
            channel=channel_of(ctx),
            proactive=True,
            run_id=ctx.run_id,
            workflow=ctx.workflow,
            message_type="announcement",
        )
        if outcome.status in ("sent", "deferred"):
            ctx.kv.set(key, outcome.status)
            report[outcome.status].append(sid)
        else:
            report["skipped"].append(f"{sid}: {outcome.reason}")
    await sheets.update_row(ANNOUNCEMENTS, row.index, {"status": "sent"})
    return report


async def announcement_audience(
    ctx: ToolContext, row: Row
) -> list[tuple[Row, tuple[Contact, str] | None]]:
    batch = row.values.get("batch", "").strip()
    students = await ctx.connectors.sheets.read_rows(STUDENTS)
    if batch.upper() != "ALL":
        students = [s for s in students if s.values.get("batch", "").lower() == batch.lower()]
    return [(s, recipient_for(s)) for s in students]


TOOLS: tuple[AnyTool, ...] = (
    coaching_course_info,
    coaching_save_enquiry,
    coaching_fee_status,
    coaching_route_doubt,
    coaching_send_fee_reminder,
    coaching_broadcast_announcement,
)
