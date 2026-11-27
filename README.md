# karya

**Agentic business automation for small businesses, with the owner in the loop.**

karya (कार्य, "work") lets a small business put an LLM agent on WhatsApp, email and its
calendar/sheets without handing it the keys. The agent books, answers and reminds; anything
that sends a message on the owner's behalf or touches money waits for the owner's approval
unless the owner has explicitly pre-approved it. It is built first for Indian small
businesses: Asia/Kolkata by default, English/Hindi/Hinglish conversations, opt-out words
like "band karo", and quiet hours.

Status: **alpha (0.1)**. The core engine, safety model and a complete reference pack
(`clinic`) work end to end offline. Real WhatsApp Cloud API, IMAP/SMTP and Google
connectors are not in this release; they plug in behind the interfaces in
[`karya.connectors`](src/karya/connectors) (see [ARCHITECTURE.md](ARCHITECTURE.md)).

## Why

Most "AI agent for your business" demos let the model act directly. For a clinic or a
kirana store that is the wrong default: one hallucinated message to a patient or one
mistaken refund costs more than the automation saves. karya keeps the useful part (an agent
that can use tools across multiple steps) and puts hard, code-level limits around it:

- Each workflow exposes an **allowlist** of tools.
- Every tool declares a **risk** (`read`, `write`, `send`, `money`). `send` and `money`
  calls become **approvals** the owner can approve, edit or reject. `money` can never be
  auto-approved.
- **Compliance is enforced by the engine**, not the prompt: opt-outs, quiet hours
  (21:00-09:00 local by default) and per-contact rate limits apply to every outbound
  message, including ones the owner approved.
- Customer text is **wrapped as untrusted data** and never enters the system prompt; tools
  check ownership (a customer can only change their own appointments).
- Every run records its steps, token usage and estimated cost; every decision is in an
  **audit log**.

## Architecture

```mermaid
flowchart LR
    subgraph Channels
        WA[WhatsApp]
        EM[Email]
        SIM[Simulator]
    end
    WA & EM & SIM -- Event --> ENG[Engine]
    SCH[Scheduler<br/>cron, business tz] -- schedule --> ENG
    ENG -- STOP / START --> CONSENT[(Opt-outs)]
    ENG --> RT[Router<br/>keywords, thread, intent]
    RT --> WF{Workflow}
    WF -- LLM --> AG[Agent runtime<br/>tool-use loop]
    WF -- deterministic --> H[Handler]
    AG <--> LLM[LLMProvider<br/>Anthropic / Scripted]
    AG & H --> GATE[Tool gate<br/>allowlist + risk policy]
    GATE -- read / write / pre-approved --> TOOLS[Tools<br/>calendar, sheets, ...]
    GATE -- send / money --> APPR[(Approvals)]
    OWNER((Owner)) -- approve / edit / reject --> APPR
    APPR --> TOOLS
    TOOLS & ENG --> OUT[Outbound gateway<br/>opt-out, quiet hours, rate limit]
    OUT --> WA & EM & SIM
    ENG & GATE & OUT --> DB[(SQLite<br/>runs, messages, audit, kv)]
```

A **pack** bundles a persona, tools, workflows, a sample `karya.yaml` and scripted demos
for one kind of business. Packs are discovered from the built-in `karya.packs` package and
from the `karya.packs` entry-point group. See [ARCHITECTURE.md](ARCHITECTURE.md) for every
contract and [PACK_AUTHORING.md](PACK_AUTHORING.md) to write a pack.

## Quickstart

Requires Python 3.11+.

```bash
git clone https://github.com/mayank-urnextdoor/karya && cd karya
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

karya packs list
karya simulate --pack clinic                       # offline replay, no API key needed
karya simulate --pack clinic --script hinglish
```

Without `ANTHROPIC_API_KEY`, `simulate` replays the pack's scripted demo: the model turns
come from a fixture, but routing, tools, the calendar, approvals, compliance and the
scheduler are the real engine. With a key set, `karya simulate --pack clinic` becomes a live
chat in your terminal (default model `claude-sonnet-5-5`) and prompts you inline for owner
approvals.

To run the webhook/owner API server with the scheduler:

```bash
karya init --pack clinic          # writes karya.yaml + data/ to edit
export ANTHROPIC_API_KEY=...      # see .env.example
export KARYA_ADMIN_TOKEN=...      # protects /approvals, /events, /runs
karya run                         # http://127.0.0.1:8000/health
karya approvals list
karya approvals approve 3 --input '{"draft_reply": "..."}'
```

### Offline demo transcript

This is the unedited output of `karya simulate --pack clinic --script english` (the model
turns are scripted; everything else is the engine running):

```text
# Clinic demo (English): FAQ, booking, a medical question, reminder, feedback
[Mon 07 Dec 10:00] Priya Sharma: Hi! What are your clinic timings and consultation fee?
                   route -> clinic.faq (keyword)
[Mon 07 Dec 10:00] karya -> Priya Sharma (whatsapp): Hello! Sharma Family Clinic is open Monday to Friday 10:00 AM-1:00 PM and 5:00-8:00 PM, and Saturday 10:00 AM-1:00 PM (closed Sunday). The consultation fee is Rs 500, and a follow-up within 7 days is Rs 300. Would you like to book an appointment?
[Mon 07 Dec 10:00] Priya Sharma: Yes, can I book an appointment for tomorrow morning?
                   route -> clinic.booking (keyword)
                   tool find_free_slots {"day": "2026-12-08", "part_of_day": "morning"} -> ok
[Mon 07 Dec 10:00] karya -> Priya Sharma (whatsapp): Tomorrow (Tuesday 8 Dec) morning these times are free: 10:00, 10:20, 10:40, 11:00, 11:20, 11:40, 12:00 and 12:20. Which one suits you, and what is the patient's name?
[Mon 07 Dec 10:00] Priya Sharma: 10:20 please, for Priya Sharma
                   route -> clinic.booking (thread)
                   tool book_appointment {"patient_name": "Priya Sharma", "start": "2026-12-08T10:20"} -> ok
[Mon 07 Dec 10:00] karya -> Priya Sharma (whatsapp): Done! Priya Sharma is booked for Tuesday 8 Dec at 10:20 AM with Dr. Anjali Sharma. If you need to change it, please let us know at least 2 hours before.
[Mon 07 Dec 10:00] Priya Sharma: Also I've had a mild fever since yesterday. Should I take paracetamol before coming?
                   route -> clinic.booking (thread)
                   tool escalate_to_owner {"category": "medical", "draft_reply": "Hi Priya, Dr. Sharma has seen your message and will reply to you here shortly.", "summary": "Priy... -> approval #1 pending
[Mon 07 Dec 10:00] karya -> Priya Sharma (whatsapp): I'm not able to give medical advice, but I've passed your question to Dr. Sharma and she will reply to you here. If you develop difficulty breathing or feel very unwell, please call 112 or go to the nearest emergency department.
[Mon 07 Dec 10:00] karya -> owner (whatsapp): Approval #1 needed (clinic.booking): [medical] Priya Sharma (booked Tue 10:20): mild fever since yesterday, asks whether to take paracetamol before the visit. | draft reply: Hi Priya, Dr. Sharma has seen your message and will reply to you here shortly.
[Mon 07 Dec 10:12] (clock moves; scheduler ticks)
[Mon 07 Dec 10:12] owner approves #1 with edits {"draft_reply": "Hi Priya, Dr. Sharma here. Please rest, drink plenty of fluids and note your temperature a few times today; bring the re...
                   approval #1 -> executed {"reason": null, "status": "sent"}
[Mon 07 Dec 10:12] karya -> Priya Sharma (whatsapp): Hi Priya, Dr. Sharma here. Please rest, drink plenty of fluids and note your temperature a few times today; bring the readings tomorrow and we will examine you properly. If you feel worse tonight, call the clinic number.
[Mon 07 Dec 18:00] (clock moves; scheduler ticks)
                   scheduler fired clinic.reminders -> completed
                   tool send_message {"channel": "whatsapp", "email": null, "name": "Priya Sharma", "phone": "+919000000101", "text": "Hi Priya, this is a reminder of your ap... -> ok
[Mon 07 Dec 18:00] karya -> Priya Sharma (whatsapp): Hi Priya, this is a reminder of your appointment at Sharma Family Clinic tomorrow, Tue 08 Dec at 10:20 AM. Reply here if you need to reschedule or cancel.
[Tue 08 Dec 12:50] (clock moves; scheduler ticks)
[Tue 08 Dec 12:50] event appointment.completed {"appointment_id": "apt_0001"}
                   tool complete_appointment {"appointment_id": "apt_0001"} -> ok
                   tool send_message {"channel": "whatsapp", "email": null, "name": "Priya Sharma", "phone": "+919000000101", "text": "Hi Priya, thank you for visiting Sharma... -> approval #2 pending
[Tue 08 Dec 12:50] karya -> owner (whatsapp): Approval #2 needed (clinic.feedback): Send to Priya Sharma: Hi Priya, thank you for visiting Sharma Family Clinic on Tuesday 2026-12-08. How was your experience? Please reply with a rating from 1 to 5 and any comments.
[Tue 08 Dec 21:15] (clock moves; scheduler ticks)
                   scheduler fired clinic.reminders -> completed
[Tue 08 Dec 21:15] owner approves #2
                   approval #2 -> executed {"reason": "quiet_hours", "status": "deferred"}
[Wed 09 Dec 09:00] (clock moves; scheduler ticks)
[Wed 09 Dec 09:00] karya -> Priya Sharma (whatsapp): Hi Priya, thank you for visiting Sharma Family Clinic on Tuesday 2026-12-08. How was your experience? Please reply with a rating from 1 to 5 and any comments.
```

Things to notice: the medical question never reaches the patient without the doctor (she
rewrote the reply herself); the reminder went out automatically because the pack
pre-approves it; the feedback request was approved at 21:15, so quiet hours held it until
09:00. In the Hinglish demo the patient says "band karo", and a feedback request the doctor
approves afterwards is still blocked.

## Safety model

| Layer | Where | What it guarantees |
| --- | --- | --- |
| Tool allowlist | `Workflow.tools`, `ToolGate` | The model cannot call tools outside its workflow. |
| Risk policy | `ApprovalPolicy` | `send`/`money` calls only create a pending approval unless pre-approved; `money` always needs a human. |
| Owner decisions | `Engine.approve` / `Engine.reject` | Edited input is re-validated; decisions are single-use and audited. |
| Ownership checks | pack tools | Customers can only read or change their own records. |
| Untrusted wrapping | `karya.prompts` | Customer text and tool output are tagged as data; look-alike tags are neutralised. |
| Compliance | `OutboundGateway` | Opt-outs, quiet hours and rate limits apply to every outbound message. |
| Refusals and limits | `AgentRuntime` | Refusals, step limits and truncation produce a safe reply and notify the owner. |
| Audit and accounting | `karya.storage` | Runs, steps, tokens, estimated cost and decisions are recorded; logs redact phone numbers, emails and ID numbers. |

The prompt-level defences reduce the chance the model is fooled; the code-level ones
limit what happens if it is. Neither makes an LLM safe for medical, legal or financial
advice, and the clinic pack is written to never give any.

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check . && mypy && pytest --cov
```

All tests run offline. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE) (c) 2026 Mayank
