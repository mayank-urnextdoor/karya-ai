"""CA / tax firm pack: client operations for a chartered accountant's practice.

The catalogue calls this pack ``ca-firm``; pack names are ``[a-z0-9_]``, so it is
``ca_firm`` here (workflows ``ca_firm.<name>``).

Workflows
---------
``ca_firm.documents``           chat: document checklist, client says a document was sent
                                (LLM; marks it ``submitted``, staff mark ``received``)
``ca_firm.queries``             chat, default route: engagement status ("is my return
                                filed?"), invoices, payment reports (LLM; ``ca_report_payment``
                                is a ``money`` tool, so the owner always confirms)
``ca_firm.deadline_reminders``  10:00 daily: due dates from the firm's ``due_dates`` sheet;
                                one owner approval per due date and offset, which doubles as
                                the firm verifying that date (deterministic)
``ca_firm.invoice_followups``   11:00 daily: polite reminders for unpaid invoices on the
                                ``policies.invoice_followup_days`` cadence, each approved by
                                the owner; after ``policies.invoice_escalate_after_days`` the
                                owner is told instead (deterministic)

The agent never gives tax or legal advice, never interprets tax law or estimates
liability, and never states a due date that is not in the firm's sheet: such questions go
to the CA through ``escalate_to_owner``. It does not message people who are not clients
(ICAI rules on soliciting work).

Profile keys read: ``services.reminder_channel`` (default ``whatsapp``),
``policies.invoice_followup_days`` (default ``[1, 7, 15]``, days after the due date),
``policies.invoice_escalate_after_days`` (default ``30``). Sheet tabs: see
:mod:`karya.packs.ca_firm.tools`. Proactive messages follow each client's language (see
:mod:`karya.packs.ca_firm.language`).
"""

from __future__ import annotations

from pathlib import Path

from karya.connectors.base import ConnectorRegistry
from karya.connectors.stores import InMemorySheetsStore
from karya.pack import Pack
from karya.packs.ca_firm.tools import (
    CLIENTS,
    DUE_DATES,
    INVOICES,
    SHEET_HEADERS,
    TOOLS,
    client_contact,
    invoice_text,
    is_opted_out,
    parse_day,
    run_day,
    services_of,
)
from karya.workflows import Workflow, WorkflowContext, on_message, on_schedule

ROOT = Path(__file__).parent

PERSONA = """\
You are the WhatsApp client-operations assistant of a chartered accountancy (CA) firm in
India. You help existing clients with their document checklists, the status of their
engagements (for example whether a return has been filed), and their fee invoices. You are
polite, brief and professional; use "ji" naturally in Hindi or Hinglish. Reply in the
client's language (English, Hindi or Hinglish).

You are NOT a chartered accountant and must never give tax, accounting or legal advice:
no opinion on which regime, deduction, section or form applies, no interpretation of tax
law or notices, no estimate of tax, interest, late fee or refund, and no due date that did
not come from a tool result. When a message asks for any of that:
1. Call escalate_to_owner with category "other", a one-line summary for the CA, and a
   draft_reply that contains no advice (e.g. "CA Mehta has seen your question and will
   reply to you here.").
2. Tell the client the CA has been informed and will reply here.

Other rules:
- Only talk about the client's own records, as returned by the tools.
- Ask clients NOT to type PAN, Aadhaar or bank details in chat; documents go to their secure
  upload folder.
- Do not promote the firm's services or invite new business. If the sender is not a
  client, say the team will call back and escalate with category "other".
- Complaints, fee disputes and anything sensitive: escalate_to_owner.
"""

DOCUMENTS_INSTRUCTIONS = """\
- Call ca_document_checklist before saying what is pending; list only items it returned, with the
  upload folder link.
- When the client says they have sent or uploaded a document, call
  ca_note_document_submitted with the item exactly as ca_document_checklist shows it.
  Say the team will verify it; never say it has been received or checked.
- If a tool returns an ERROR, explain briefly and offer to have the team call back.
"""

QUERIES_INSTRUCTIONS = """\
- "Is my return filed?" and similar: call ca_engagement_status and repeat the recorded
  status exactly; do not add predictions (e.g. refund timing).
- Invoice questions: call ca_my_invoices.
- When the client says they paid an invoice, call ca_my_invoices, then ca_report_payment with the
  amount and the reference they gave. Say the team will confirm once it is matched; never
  say it is marked paid before the tool result confirms it.
- After an owner decision you may be asked to write a follow-up; keep it to one line.
"""


def _list(value: object, default: list[int]) -> list[int]:
    if isinstance(value, list) and all(isinstance(v, int) for v in value):
        return sorted(value)
    return default


async def propose_deadline_reminders(wf: WorkflowContext) -> None:
    """For each due date hitting a reminder offset today, ask the owner once."""
    ctx = wf.tool_ctx
    today = run_day(ctx, wf.event.raw)
    sheets = ctx.connectors.sheets
    clients = await sheets.read_rows(CLIENTS)
    for row in await sheets.read_rows(DUE_DATES):
        v = row.values
        due = parse_day(v.get("due_date", ""))
        if due is None:
            continue
        service = v.get("service", "").upper()
        engaged = [
            c
            for c in clients
            if service in services_of(c)
            and c.values.get("consent", "").lower() == "yes"
            and not is_opted_out(ctx, client_contact(c))
        ]
        if not engaged:
            continue
        for part in v.get("remind_days_before", "").split(";"):
            if not part.strip().isdigit():
                continue
            offset = int(part)
            if (due - today).days != offset:
                continue
            key = f"deadline:{v['due_id']}:{due.isoformat()}:{offset}"
            if ctx.kv.get(key):
                continue
            outcome = await wf.call_tool(
                "ca_send_deadline_reminders",
                {
                    "due_id": v["due_id"],
                    "due_date": due.isoformat(),
                    "description": v.get("description", ""),
                    "source": v.get("source", ""),
                    "offset_days": offset,
                },
            )
            ctx.kv.set(key, {"status": outcome.status, "approval_id": outcome.approval_id})


async def propose_invoice_followups(wf: WorkflowContext) -> None:
    """Polite reminders for unpaid invoices on the firm's cadence; owner approves each."""
    ctx = wf.tool_ctx
    today = run_day(ctx, wf.event.raw)
    cadence = _list(ctx.profile.policies.get("invoice_followup_days"), [1, 7, 15])
    escalate_after = int(ctx.profile.policies.get("invoice_escalate_after_days", 30))
    sheets = ctx.connectors.sheets
    for invoice in await sheets.read_rows(INVOICES):
        v = invoice.values
        due = parse_day(v.get("due_on", ""))
        if v.get("status", "").lower() != "unpaid" or due is None:
            continue
        overdue = (today - due).days
        if overdue < cadence[0]:
            continue
        clients = await sheets.find_rows(CLIENTS, client_id=v.get("client_id", ""))
        if not clients:
            continue
        client = clients[0]
        if overdue >= escalate_after:
            key = f"invoice:{v['invoice_id']}:escalated"
            if not ctx.kv.get(key):
                await ctx.outbound.notify_owner(
                    f"Invoice {v['invoice_id']} ({client.values.get('name', '')}, Rs "
                    f"{v.get('amount_inr', '')}) is {overdue} days overdue after "
                    f"{v.get('reminders_sent') or 0} reminder(s). No more automatic "
                    "reminders; please follow up personally."
                )
                ctx.kv.set(key, {"overdue_days": overdue})
            continue
        if client.values.get("consent", "").lower() != "yes":
            continue  # no reminder consent: the team follows up personally
        step = max(d for d in cadence if d <= overdue)
        key = f"invoice:{v['invoice_id']}:{step}"
        if ctx.kv.get(key) or is_opted_out(ctx, client_contact(client)):
            continue
        outcome = await wf.call_tool(
            "ca_send_invoice_reminder",
            {
                "invoice_id": v["invoice_id"],
                "client_name": client.values.get("name", ""),
                "step_days": step,
                "text": invoice_text(ctx, client, invoice),
            },
        )
        ctx.kv.set(key, {"status": outcome.status, "approval_id": outcome.approval_id})


async def setup(registry: ConnectorRegistry, data_dir: Path) -> None:
    """Register an in-memory sheets store unless a real one exists, and seed our tabs.

    If another pack already registered an in-memory store, our tabs are added to it (the
    core has no per-pack store namespace, so this avoids losing them in multi-pack configs).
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
    name="ca_firm",
    title="CA / tax firm client desk",
    description="Document checklists, firm-maintained deadline reminders, engagement status "
    "and invoice follow-ups for a CA practice, with every tax question escalated to the CA.",
    persona=PERSONA,
    tools=TOOLS,
    workflows=(
        Workflow(
            name="documents",
            description="Document checklist and documents the client has sent",
            trigger=on_message(
                keywords=[
                    "document",
                    "documents",
                    "docs",
                    "checklist",
                    "pending",
                    "form 16",
                    "form16",
                    "upload",
                    "uploaded",
                    "statement",
                    "papers",
                    "bhej diya",
                    "bhej di",
                    "bheja",
                    "kaunse documents",
                    "kya bhejna",
                    "baaki",
                    "kagaz",
                ],
                intents=["documents"],
                priority=10,
            ),
            tools=("ca_document_checklist", "ca_note_document_submitted", "escalate_to_owner"),
            instructions=DOCUMENTS_INSTRUCTIONS,
        ),
        Workflow(
            name="queries",
            description="Engagement status, invoices and payments; everything else",
            trigger=on_message(
                keywords=[
                    "status",
                    "filed",
                    "file",
                    "itr",
                    "return",
                    "invoice",
                    "bill",
                    "fees",
                    "payment",
                    "paid",
                    "kar diya",
                    "hua kya",
                    "ho gaya",
                ],
                intents=["status", "billing"],
                default=True,
            ),
            tools=(
                "ca_engagement_status",
                "ca_my_invoices",
                "ca_report_payment",
                "escalate_to_owner",
            ),
            instructions=QUERIES_INSTRUCTIONS,
            resume_after_approval=True,
        ),
        Workflow(
            name="deadline_reminders",
            description="Reminders before the due dates in the firm's due_dates sheet; the "
            "owner approves (and so verifies) each due date before anything is sent",
            trigger=on_schedule("0 10 * * *"),
            tools=("ca_send_deadline_reminders",),
            handler=propose_deadline_reminders,
        ),
        Workflow(
            name="invoice_followups",
            description="Polite reminders for unpaid fee invoices; owner approves each",
            trigger=on_schedule("0 11 * * *"),
            tools=("ca_send_invoice_reminder",),
            handler=propose_invoice_followups,
        ),
    ),
    root=ROOT,
    setup=setup,
    required_stores=("sheets",),
    languages=("en", "hi", "hinglish"),
    tags=("professional-services", "tax", "documents"),
)
