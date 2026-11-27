"""CA firm tools: checklists, engagement status, invoices, deadline and invoice reminders.

Store used: ``sheets`` (:class:`SheetsStore`) with these tabs, all maintained by the firm:

``clients``      client_id, name, phone, email, services (``;``-separated, e.g. ``ITR;GST``),
                 language (``en`` | ``hi`` | ``hinglish``), consent (``yes`` = agreed to
                 WhatsApp reminders)
``checklists``   client_id, service, period, item, status (``pending`` | ``submitted`` |
                 ``received``), folder_link, submission_ref, updated_on
``due_dates``    due_id, service, period, description, due_date (ISO), remind_days_before
                 (``;``-separated offsets, e.g. ``7;2``), source
``engagements``  client_id, service, period, status, updated_on
``invoices``     invoice_id, client_id, amount_inr, issued_on, due_on, status (``unpaid`` |
                 ``paid``), reminders_sent, last_reminder_on, payment_ref, paid_on

Statutory due dates change by notification, so they live only in the ``due_dates`` tab;
nothing in this package knows a tax due date. PAN, Aadhaar, bank statements and returns
are never stored in the sheet: ``folder_link`` points to a restricted folder and
``submission_ref`` only holds attachment references (URL or file name).

Profile keys read: ``services.reminder_channel`` (default ``whatsapp``).

Security: a client can only read or change rows whose ``client_id`` belongs to the phone
or email they are messaging from. "Missing" and "not yours" give the same error.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field

from karya.connectors.stores import Row
from karya.events import Contact
from karya.packs.ca_firm.language import Lang, contact_language, pick, remember_language
from karya.tools import AnyTool, ToolContext, ToolError, tool

CLIENTS = "clients"
CHECKLISTS = "checklists"
DUE_DATES = "due_dates"
ENGAGEMENTS = "engagements"
INVOICES = "invoices"

SHEET_HEADERS: dict[str, list[str]] = {
    CLIENTS: ["client_id", "name", "phone", "email", "services", "language", "consent"],
    CHECKLISTS: [
        "client_id",
        "service",
        "period",
        "item",
        "status",
        "folder_link",
        "submission_ref",
        "updated_on",
    ],
    DUE_DATES: [
        "due_id",
        "service",
        "period",
        "description",
        "due_date",
        "remind_days_before",
        "source",
    ],
    ENGAGEMENTS: ["client_id", "service", "period", "status", "updated_on"],
    INVOICES: [
        "invoice_id",
        "client_id",
        "amount_inr",
        "issued_on",
        "due_on",
        "status",
        "reminders_sent",
        "last_reminder_on",
        "payment_ref",
        "paid_on",
    ],
}

DEADLINE_TEMPLATES: dict[Lang, str] = {
    "en": (
        "Hello {name}, a reminder from {firm}: {description} ({period}) is due on {date}. "
        "{pending}Reply here if you have any questions."
    ),
    "hinglish": (
        "Namaste {name} ji, {firm} se reminder: {description} ({period}) ki due date "
        "{date} hai. {pending}Koi sawaal ho to yahin reply kijiye."
    ),
    "hi": (
        "नमस्ते {name} जी, {firm} की ओर से याद दिलाना: {description} ({period}) की अंतिम "
        "तिथि {date} है। {pending}कोई सवाल हो तो यहीं जवाब दें।"
    ),
}
PENDING_TEMPLATES: dict[Lang, str] = {
    "en": "We are still waiting for: {items}. Please upload them to your secure folder: {link} ",
    "hinglish": (
        "Abhi ye documents baaki hain: {items}. Inhe apne secure folder mein upload kar "
        "dijiye: {link} "
    ),
    "hi": "ये दस्तावेज़ अभी बाकी हैं: {items}। कृपया इन्हें अपने सुरक्षित फ़ोल्डर में अपलोड करें: {link} ",
}
NOTHING_PENDING: dict[Lang, str] = {
    "en": "We have everything we need from you for this. ",
    "hinglish": "Iske liye aapki taraf se sab documents mil gaye hain. ",
    "hi": "इसके लिए आपकी ओर से सभी दस्तावेज़ मिल गए हैं। ",
}
INVOICE_TEMPLATES: dict[Lang, str] = {
    "en": (
        "Hello {name}, a gentle reminder that invoice {invoice_id} for Rs {amount} (due "
        "{due}) is still open in our records. If you have already paid, please share the "
        "payment reference here and ignore this message. Thank you!"
    ),
    "hinglish": (
        "Namaste {name} ji, ek chhota sa reminder: invoice {invoice_id} (Rs {amount}, due "
        "{due}) abhi hamare records mein open hai. Agar payment ho chuka hai to bas payment "
        "reference yahin bhej dijiye. Dhanyavaad!"
    ),
    "hi": (
        "नमस्ते {name} जी, एक छोटा सा अनुस्मारक: इनवॉइस {invoice_id} (Rs {amount}, देय तिथि "
        "{due}) हमारे रिकॉर्ड में अभी खुला है। यदि भुगतान हो चुका है तो कृपया भुगतान "
        "संदर्भ यहीं भेज दें। धन्यवाद!"
    ),
}


# --------------------------------------------------------------------------- helpers
def services_of(row: Row) -> set[str]:
    return {s.strip().upper() for s in row.values.get("services", "").split(";") if s.strip()}


def nice_date(value: str) -> str:
    try:
        return f"{date.fromisoformat(value):%d %b %Y}"
    except ValueError:
        return value


def client_contact(row: Row) -> Contact:
    v = row.values
    return Contact(phone=v.get("phone") or None, email=v.get("email") or None, name=v.get("name"))


def first_name(row: Row) -> str:
    return (row.values.get("name", "").split(" ") or [""])[0] or "there"


def is_opted_out(ctx: ToolContext, contact: Contact) -> bool:
    record = ctx.db.contacts.by_key(contact.key)
    return bool(record and record.opted_out)


def channel_of(ctx: ToolContext) -> str:
    return str(ctx.profile.services.get("reminder_channel", "whatsapp"))


async def own_client(ctx: ToolContext) -> Row:
    """The client row for the person in this conversation."""
    contact = ctx.require_contact()
    sheets = ctx.connectors.sheets
    rows: list[Row] = []
    if contact.phone:
        rows = await sheets.find_rows(CLIENTS, phone=contact.phone)
    if not rows and contact.email:
        rows = await sheets.find_rows(CLIENTS, email=contact.email)
    if not rows:
        raise ToolError(
            "this number is not registered as a client of the firm; offer to have the "
            "team call back (do not promote the firm's services)"
        )
    return rows[0]


async def pending_items(ctx: ToolContext, client_id: str, service: str, period: str) -> list[Row]:
    rows = await ctx.connectors.sheets.find_rows(
        CHECKLISTS, client_id=client_id, service=service, period=period
    )
    return [r for r in rows if r.values.get("status", "").lower() == "pending"]


def _checklist_view(row: Row) -> dict[str, str]:
    v = row.values
    return {k: v.get(k, "") for k in ("service", "period", "item", "status")}


# --------------------------------------------------------------------------- tools
class ChecklistQuery(BaseModel):
    service: str = Field(
        default="", description="Service to filter by, e.g. ITR or GST; empty for all"
    )


@tool(risk="read")
async def ca_document_checklist(ctx: ToolContext, args: ChecklistQuery) -> dict[str, object]:
    """List the document checklist (pending / submitted / received) for this client."""
    remember_language(ctx)
    client = await own_client(ctx)
    rows = await ctx.connectors.sheets.find_rows(CHECKLISTS, client_id=client.values["client_id"])
    if args.service:
        rows = [r for r in rows if r.values.get("service", "").lower() == args.service.lower()]
    links = sorted({r.values.get("folder_link", "") for r in rows} - {""})
    return {
        "client_name": client.values.get("name", ""),
        "items": [_checklist_view(r) for r in rows],
        "upload_folder": links[0] if links else "",
    }


class SubmittedInput(BaseModel):
    service: str = Field(description="Service of the checklist item, e.g. ITR or GST")
    item: str = Field(
        min_length=2, description="Checklist item exactly as ca_document_checklist shows it"
    )


@tool(risk="write", summary=lambda a: f"Mark '{a.item}' ({a.service}) as submitted")
async def ca_note_document_submitted(ctx: ToolContext, args: SubmittedInput) -> dict[str, str]:
    """Record that the client says they sent a checklist document. Marks it `submitted`
    (staff verify and mark it `received`); stores only attachment references."""
    remember_language(ctx)
    client = await own_client(ctx)
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(
        CHECKLISTS, client_id=client.values["client_id"], service=args.service
    )
    match = [r for r in rows if r.values.get("item", "").lower() == args.item.strip().lower()]
    if not match:
        names = ", ".join(r.values.get("item", "") for r in rows) or "none"
        raise ToolError(f"no checklist item {args.item!r} for {args.service}; items: {names}")
    row = match[0]
    if row.values.get("status", "").lower() == "received":
        return {**_checklist_view(row), "note": "already received by the team"}
    refs = []
    if ctx.event is not None:
        refs = [a.url or a.filename or a.kind for a in ctx.event.attachments]
    reference = "; ".join(refs) if refs else f"client says sent ({ctx.channel or 'chat'})"
    updated = await sheets.update_row(
        CHECKLISTS,
        row.index,
        {
            "status": "submitted",
            "submission_ref": reference,
            "updated_on": ctx.now_local().date().isoformat(),
        },
    )
    return {**_checklist_view(updated), "attachments_recorded": str(len(refs))}


class NoInput(BaseModel):
    pass


@tool(risk="read")
async def ca_engagement_status(ctx: ToolContext, args: NoInput) -> list[dict[str, str]]:
    """Status of this client's engagements (e.g. ITR filed?) exactly as the firm recorded it."""
    remember_language(ctx)
    client = await own_client(ctx)
    rows = await ctx.connectors.sheets.find_rows(ENGAGEMENTS, client_id=client.values["client_id"])
    keys = ("service", "period", "status", "updated_on")
    return [{k: r.values.get(k, "") for k in keys} for r in rows]


@tool(risk="read")
async def ca_my_invoices(ctx: ToolContext, args: NoInput) -> list[dict[str, str]]:
    """This client's fee invoices and whether they are paid."""
    remember_language(ctx)
    client = await own_client(ctx)
    rows = await ctx.connectors.sheets.find_rows(INVOICES, client_id=client.values["client_id"])
    keys = ("invoice_id", "amount_inr", "issued_on", "due_on", "status")
    return [{k: r.values.get(k, "") for k in keys} for r in rows]


class PaymentInput(BaseModel):
    invoice_id: str = Field(description="Invoice id from ca_my_invoices, e.g. INV-2026-014")
    amount_inr: int = Field(gt=0, description="Amount the client says they paid, in rupees")
    reference: str = Field(
        min_length=2, max_length=80, description="Payment reference the client gave (UPI ref)"
    )


@tool(
    risk="money",
    summary=lambda a: f"Mark {a.invoice_id} paid: Rs {a.amount_inr}, ref {a.reference}",
)
async def ca_report_payment(ctx: ToolContext, args: PaymentInput) -> dict[str, str]:
    """Record a payment the client reports for one of their invoices. Runs only after the
    owner confirms the money arrived; until then the invoice stays unpaid."""
    remember_language(ctx)
    client = await own_client(ctx)
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(INVOICES, invoice_id=args.invoice_id)
    if not rows or rows[0].values.get("client_id") != client.values["client_id"]:
        raise ToolError(f"no invoice {args.invoice_id} for this client")
    row = rows[0]
    if row.values.get("status", "").lower() == "paid":
        raise ToolError(f"invoice {args.invoice_id} is already marked paid")
    updated = await sheets.update_row(
        INVOICES,
        row.index,
        {
            "status": "paid",
            "payment_ref": f"{args.reference} (Rs {args.amount_inr})",
            "paid_on": ctx.now_local().date().isoformat(),
        },
    )
    return {"invoice_id": args.invoice_id, "status": updated.values["status"]}


class DeadlineInput(BaseModel):
    due_id: str
    due_date: date = Field(description="Due date as it stands in the due_dates sheet")
    description: str
    source: str = ""
    offset_days: int = Field(ge=0)


def _deadline_summary(a: DeadlineInput) -> str:
    return (
        f"Deadline reminder: {a.description} due {a.due_date:%d %b %Y} ({a.offset_days} days "
        f"before) to engaged clients. Source: {a.source or 'not given'}. Approving confirms "
        "the date is correct."
    )


@tool(risk="send", summary=_deadline_summary)
async def ca_send_deadline_reminders(ctx: ToolContext, args: DeadlineInput) -> dict[str, Any]:
    """Send one due-date reminder to every consenting client engaged for the service,
    listing their pending documents, each in the client's language."""
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(DUE_DATES, due_id=args.due_id)
    if not rows:
        raise ToolError(f"due date {args.due_id} is no longer in the due_dates sheet")
    due = rows[0].values
    if due.get("due_date") != args.due_date.isoformat():
        raise ToolError(
            f"due date for {args.due_id} changed in the sheet to {due.get('due_date')}; "
            "nothing sent, the next run will propose the new date"
        )
    service = due.get("service", "").upper()
    report: dict[str, Any] = {"sent": [], "deferred": [], "skipped": []}
    for client in await sheets.read_rows(CLIENTS):
        v = client.values
        if service not in services_of(client) or v.get("consent", "").lower() != "yes":
            continue
        contact = client_contact(client)
        if is_opted_out(ctx, contact):
            report["skipped"].append(f"{v['client_id']}: opted out")
            continue
        lang = contact_language(ctx, contact, v.get("language", ""))
        items = await pending_items(ctx, v["client_id"], due.get("service", ""), due["period"])
        if items:
            links = sorted({r.values.get("folder_link", "") for r in items} - {""})
            pending = pick(
                PENDING_TEMPLATES,
                lang,
                items=", ".join(r.values["item"] for r in items),
                link=links[0] if links else "-",
            )
        else:
            pending = NOTHING_PENDING[lang]
        text = pick(
            DEADLINE_TEMPLATES,
            lang,
            name=first_name(client),
            firm=ctx.profile.name,
            description=due.get("description", ""),
            period=due.get("period", ""),
            date=nice_date(due["due_date"]),
            pending=pending,
        )
        outcome = await ctx.outbound.send(
            contact,
            text,
            channel=channel_of(ctx),
            proactive=True,
            run_id=ctx.run_id,
            workflow=ctx.workflow,
        )
        bucket = outcome.status if outcome.status in ("sent", "deferred") else "skipped"
        label = v["client_id"] if bucket != "skipped" else f"{v['client_id']}: {outcome.reason}"
        report[bucket].append(label)
    return report


class InvoiceReminderInput(BaseModel):
    invoice_id: str
    client_name: str = ""
    step_days: int = Field(ge=0, description="Days past due this reminder belongs to")
    text: str = Field(min_length=10, max_length=1000)


@tool(
    risk="send",
    summary=lambda a: (
        f"Invoice reminder {a.invoice_id} (day {a.step_days}) to {a.client_name}: {a.text}"
    ),
)
async def ca_send_invoice_reminder(ctx: ToolContext, args: InvoiceReminderInput) -> dict[str, str]:
    """Send a polite reminder for an unpaid invoice and record it on the invoice row."""
    sheets = ctx.connectors.sheets
    rows = await sheets.find_rows(INVOICES, invoice_id=args.invoice_id)
    if not rows:
        raise ToolError(f"no invoice {args.invoice_id}")
    invoice = rows[0]
    if invoice.values.get("status", "").lower() != "unpaid":
        raise ToolError(f"invoice {args.invoice_id} is no longer unpaid; reminder not sent")
    clients = await sheets.find_rows(CLIENTS, client_id=invoice.values.get("client_id", ""))
    if not clients:
        raise ToolError(f"client of invoice {args.invoice_id} not found")
    outcome = await ctx.outbound.send(
        client_contact(clients[0]),
        args.text,
        channel=channel_of(ctx),
        proactive=True,
        run_id=ctx.run_id,
        workflow=ctx.workflow,
    )
    if outcome.status in ("blocked", "failed"):
        raise ToolError(f"reminder not sent ({outcome.status}: {outcome.reason})")
    sent = int(invoice.values.get("reminders_sent") or 0) + 1
    await sheets.update_row(
        INVOICES,
        invoice.index,
        {"reminders_sent": str(sent), "last_reminder_on": ctx.now_local().date().isoformat()},
    )
    return {"status": outcome.status, "reminders_sent": str(sent)}


def invoice_text(ctx: ToolContext, client: Row, invoice: Row) -> str:
    contact = client_contact(client)
    lang = contact_language(ctx, contact, client.values.get("language", ""))
    v = invoice.values
    return pick(
        INVOICE_TEMPLATES,
        lang,
        name=first_name(client),
        invoice_id=v["invoice_id"],
        amount=v.get("amount_inr", ""),
        due=nice_date(v.get("due_on", "")),
    )


def parse_day(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def run_day(ctx: ToolContext, raw: dict[str, Any]) -> date:
    """Local date of a scheduled run (its fire time, not the time it was processed)."""
    fired = raw.get("fired_at")
    if isinstance(fired, str):
        try:
            return ctx.profile.local(datetime.fromisoformat(fired)).date()
        except ValueError:
            pass
    return ctx.now_local().date()


TOOLS: tuple[AnyTool, ...] = (
    ca_document_checklist,
    ca_note_document_submitted,
    ca_engagement_status,
    ca_my_invoices,
    ca_report_payment,
    ca_send_deadline_reminders,
    ca_send_invoice_reminder,
)
