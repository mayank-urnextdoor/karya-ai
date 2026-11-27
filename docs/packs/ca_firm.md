# `ca_firm` pack: CA / tax firm client desk

Client operations for a chartered accountant's or tax practitioner's office: document
checklists, deadline reminders from the firm's own due-date sheet, engagement status and fee
invoice follow-ups. It does not do tax work and gives no tax advice. Every tax question goes
to the CA.

The [business catalogue](../BUSINESS_CATALOG.md#ca-firm) calls this pack `ca-firm`. Pack
names must match `[a-z0-9_]`, so the pack is `ca_firm` and its workflows are
`ca_firm.<name>`.

```bash
karya init --pack ca_firm
karya simulate --pack ca_firm --script english
karya simulate --pack ca_firm --script hinglish
```

## Workflows

| Workflow | Trigger | Tools | Approval |
| --- | --- | --- | --- |
| `ca_firm.documents` | message: `documents`, `checklist`, `pending`, `form 16`, `upload`, `bhej diya`, `kaunse documents`, `baaki`, ... | `ca_document_checklist` (read), `ca_note_document_submitted` (write), `escalate_to_owner` | Escalations need the CA. Reads and writes run directly on the client's own rows. |
| `ca_firm.queries` (default) | message: `status`, `filed`, `itr`, `invoice`, `payment`, `paid`, `kar diya`, `ho gaya`, ... | `ca_engagement_status` (read), `ca_my_invoices` (read), `ca_report_payment` (**money**), `escalate_to_owner` | `ca_report_payment` always needs the CA, and money tools cannot be pre-approved. The run resumes after the decision so the client gets told the outcome. |
| `ca_firm.deadline_reminders` | schedule `0 10 * * *` | `ca_send_deadline_reminders` (send) | One approval for each due date and offset. The approval message shows the description, date and source note, so approving it is also the firm's check that the date is right. If the date in the sheet changes before approval, nothing is sent. |
| `ca_firm.invoice_followups` | schedule `0 11 * * *` | `ca_send_invoice_reminder` (send) | Every reminder needs approval, as the catalogue requires. The CA can edit the text before it goes. |

Deterministic jobs are idempotent: they keep keys in the pack's KV store,
`deadline:<due_id>:<due_date>:<offset>` and `invoice:<invoice_id>:<step>`. Re-running a job
or a missed-run catch-up never proposes the same message twice. Proactive sends go through
the outbound gateway: opted-out clients are skipped, messages sent during quiet hours wait in
the outbox until morning, and rate limits apply.

## Sheet tabs (maintained by the firm)

| Tab | Columns |
| --- | --- |
| `clients` | client_id, name, phone, email, services (`ITR;GST`), language (`en`/`hi`/`hinglish`), consent (`yes` = agreed to WhatsApp reminders) |
| `checklists` | client_id, service, period, item, status (`pending`/`submitted`/`received`), folder_link, submission_ref, updated_on |
| `due_dates` | due_id, service, period, description, due_date, remind_days_before (`7;2`), source |
| `engagements` | client_id, service, period, status, updated_on |
| `invoices` | invoice_id, client_id, amount_inr, issued_on, due_on, status (`unpaid`/`paid`), reminders_sent, last_reminder_on, payment_ref, paid_on |

The sample CSVs in `src/karya/packs/ca_firm/data/` are fictional. **Every row in
`due_dates.csv` is a sample date marked "SAMPLE DATE - verify".** Statutory due dates change
by notification, so the package code holds no tax due date (a test enforces this). Keep the
sheet current yourself.

## Profile keys

- `services.reminder_channel`: the channel for proactive messages (default `whatsapp`).
- `policies.invoice_followup_days`: the reminder cadence in days after the due date
  (default `[1, 7, 15]`). A run that was missed sends only the latest step that is due.
- `policies.invoice_escalate_after_days`: from this many days overdue (default `30`), the
  client gets no more automatic reminders. The CA gets one message asking them to follow up
  personally.

## Language

Proactive messages are templated in English, Hindi (Devanagari) and Hinglish. The language
for each client is chosen in this order:

1. the language detected in the client's own recent messages;
2. the language cached from earlier conversations;
3. the `language` column of the `clients` tab;
4. English.

The core has no per-contact language hook, so the pack keeps this logic itself
(`ca_firm/language.py`). In the conversational workflows, the model replies in the client's
language.

## Compliance notes

- **No tax or legal advice.** The persona forbids choosing a regime, deduction or form,
  interpreting a notice, and estimating tax, interest, late fees or refunds. The agent also
  never gives a due date that did not come from the sheet. All of these go to the CA through
  `escalate_to_owner`, and the CA approves or edits the holding reply.
- **No soliciting work.** Clauses (6) and (7) of Part I of the First Schedule to the
  Chartered Accountants Act, 1949 restrict soliciting clients and advertising. The pack only
  messages clients in the `clients` tab who have consented. Non-clients get no promotional
  reply and are escalated.
- **Data minimisation.** PAN, Aadhaar, bank statements and returns never go in the sheet.
  `folder_link` points to a restricted folder, and `submission_ref` stores only the
  attachment URL or file name. A document the client says they sent is marked `submitted`.
  Only staff mark it `received`.
- **Payments.** A client saying they paid changes nothing until the CA confirms it, because
  `ca_report_payment` is a `money` tool.
- **Ownership.** Every customer-facing tool looks up the client by the phone number or email
  of the conversation. A missing record and someone else's record return the same error.

## Known gaps (worked around in the pack)

- The core has no per-contact language store. The pack detects the language from message
  history and keeps a KV cache.
- `setup` only receives the store registry. When another pack has already registered an
  in-memory sheets store, `ca_firm` adds its own tabs to that store and does not replace it.
- Demo scripts cannot attach files. Attachment references are covered by
  `tests/test_pack_ca_firm.py`.
