# karya

An LLM agent for small-business customer messages that asks the owner before it does anything risky.

[![CI](https://github.com/mayank-urnextdoor/karya-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/mayank-urnextdoor/karya-ai/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/mayank-urnextdoor/karya-ai?include_prereleases&label=release)](https://github.com/mayank-urnextdoor/karya-ai/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab.svg)](pyproject.toml)

karya (कार्य, "work") answers customers on WhatsApp and email, books and reschedules
appointments, sends reminders and follows up after a visit. Anything that messages a
customer on the owner's behalf or touches money is held as an approval until the owner
says yes, and money is never auto-approved. It is written for Indian small businesses:
Asia/Kolkata by default, customers who write in Hinglish, opt-out words like "band karo",
and quiet hours at night.

> [!NOTE]
> **Status: alpha (0.1.0).** The engine, the safety model, eight business packs and the
> owner dashboard run end to end offline, with 510 tests. The real WhatsApp, email and
> Google connectors are written but have only been tested against mocks; see
> [Status and limitations](#status-and-limitations).

**Contents:** [A conversation](#a-conversation) · [Owner dashboard](#owner-dashboard) ·
[Packs](#packs) · [Safety model](#safety-model) · [Install](#install) ·
[Quickstart](#quickstart) · [CLI](#cli) · [Configuration](#configuration) ·
[Connecting real channels](#connecting-real-channels) · [Architecture](#architecture) ·
[Write your own pack](#write-your-own-pack) · [Status and limitations](#status-and-limitations) ·
[Development](#development) · [Security](#security)

## A conversation

An excerpt from `karya simulate --pack clinic --script hinglish`. The model turns come
from a script so the demo runs without an API key; routing, tools, the calendar,
approvals, opt-outs and the scheduler are the real engine.

```text
# Clinic demo (Hinglish): booking, reschedule, fees, opt-out
[Tue 08 Dec 19:30] Rahul: Namaste, kal shaam ko appointment mil sakta hai?
                   route -> clinic.booking (keyword)
                   tool find_free_slots {"day": "2026-12-09", "part_of_day": "evening"} -> ok
[Tue 08 Dec 19:30] karya -> Rahul (whatsapp): Namaste ji! Kal (Wednesday 9 Dec) shaam ko ye time khali hain: 5:00, 5:20, 5:40, 6:00, 6:20, 6:40, 7:00 aur 7:20 PM. Kaunsa time theek rahega, aur patient ka poora naam kya hai?
[Tue 08 Dec 19:30] Rahul: 5:20 wala theek hai. Naam Rahul Verma
                   route -> clinic.booking (thread)
                   tool book_appointment {"patient_name": "Rahul Verma", "start": "2026-12-09T17:20"} -> ok
[Tue 08 Dec 19:30] karya -> Rahul (whatsapp): Ho gaya ji! Rahul Verma ka appointment Wednesday 9 Dec, shaam 5:20 baje Dr. Anjali Sharma ke saath book hai. Badalna ho to kam se kam 2 ghante pehle bata dijiye.
…
[Wed 09 Dec 21:30] Rahul: band karo
                   consent: opt_out
[Wed 09 Dec 21:30] karya -> Rahul (whatsapp): You have been unsubscribed and will not receive further messages from us. Reply START to subscribe again. / Aapko ab humse aur messages nahi aayenge. Dobara shuru karne ke liye START bhejein.
[Thu 10 Dec 17:50] (clock moves; scheduler ticks)
[Thu 10 Dec 17:50] event appointment.completed {"appointment_id": "apt_0001"}
                   tool complete_appointment {"appointment_id": "apt_0001"} -> ok
                   tool send_message {"channel": "whatsapp", "email": null, "message_type": "feedback_request", "name": "Rahul Verma", "phone": "+919000000102", "text": "Hi R... -> approval #1 pending
[Thu 10 Dec 17:50] karya -> owner (whatsapp): Approval #1 needed (clinic.feedback): Send to Rahul Verma: Hi Rahul, thank you for visiting Sharma Family Clinic on Thursday 2026-12-10. How was your experience? Please reply with a rating from 1 to 5 and any comments.
…
[Thu 10 Dec 18:05] owner approves #1
                   approval #1 -> failed "message not sent (blocked: opted_out)"
```

The opt-out is handled before routing, so "band karo" never reaches the model. The
feedback request after the visit is a proactive send, so it waits for the owner. When the
owner approves it, the outbound gateway still blocks it because Rahul opted out: an
owner's approval does not override a customer's opt-out. The English demo shows a medical
question being held for the doctor, who edits the reply before it goes.

## Owner dashboard

Server-rendered (FastAPI, Jinja2, HTMX), works on a phone, no JavaScript build. The owner
approves, edits or rejects pending actions, reads conversations and replies, sees each
run's steps and estimated cost, and switches workflows on and off.

![Pending approvals in the karya dashboard](docs/images/dashboard-approvals.png)

![Workflows page showing what each workflow does on its own and what it asks about first](docs/images/dashboard-workflows.png)

Details, routes and the security design (sessions, CSRF, CSP): [docs/dashboard.md](docs/dashboard.md).

## Packs

A pack teaches karya one kind of business: a persona, tools, workflows, a sample
`karya.yaml` with sample data, and an English and a Hinglish demo script. Eight packs ship
built in:

| Pack | Workflows | Waits for the owner |
| --- | --- | --- |
| [`clinic`](src/karya/packs/clinic) | booking and rescheduling, FAQ, day-before reminders, post-visit feedback | medical questions and other escalations, every feedback request |
| [`restaurant`](docs/packs/restaurant.md) | table reservations, menu and takeaway orders, review replies, daily low-stock alert | large-party bookings, takeaway order confirmations, discounts (money), every review reply |
| [`salon`](docs/packs/salon.md) | booking with stylist slots, reminders, rebooking nudges, review requests | every rebooking nudge (promotional), review requests, escalations |
| [`real_estate`](docs/packs/real_estate.md) | lead qualification, listings with RERA details, site visits, visit reminders, follow-ups | every follow-up to a quiet lead, escalations |
| [`retail`](docs/packs/retail.md) | order status and prices, returns, low-stock alert, back-in-stock messages | every refund (money), every back-in-stock message |
| [`coaching`](docs/packs/coaching.md) | admission enquiries, doubt routing to teachers, fee reminders, batch announcements | every fee reminder, each batch broadcast, discounts, refunds and results questions |
| [`ca_firm`](docs/packs/ca_firm.md) | document checklists, filing status and invoices, deadline reminders, invoice follow-ups | payment reports (money), each deadline reminder, every invoice reminder, all tax questions |
| [`logistics`](docs/packs/logistics.md) | shipment tracking, failed-delivery rescheduling, rider route digest, proof-of-delivery photos | claims, refunds and disputes |

Some sends are pre-approved where the owner would sign off on them in bulk, such as the
clinic's day-before reminder or logistics messages with fixed text. Each pack guide says
which, and `karya.yaml` can switch any of them back to needing approval.

`karya packs list` shows what is installed. The
[business catalogue](docs/BUSINESS_CATALOG.md) covers 37 business types, with the
workflows worth automating in each, what should need approval, and the regulatory notes
a pack author should check.

## Safety model

The model proposes; code decides what actually happens. Prompt-level defences lower the
chance the model is fooled, and code-level limits bound what happens when it is.

| Control | What it does |
| --- | --- |
| Approvals by risk | Every tool declares a risk (`read`, `write`, `send`, `money`) and each workflow has a tool allowlist. `send` and `money` calls become pending approvals the owner can approve, edit or reject. Edits are re-validated, and each decision is single-use and audited. Owners can pre-approve named send tools; the engine refuses to start if a `money` tool is pre-approved. |
| Opt-out | `stop`, `unsubscribe`, `band karo`, `bandh karo` and `mat bhejo` opt a contact out; `start`, `subscribe` and `shuru karo` opt back in. Handled before routing, never seen by the model. Until they send START, opted-out contacts get nothing except the opt-out confirmation, including messages the owner already approved. |
| Quiet hours | Proactive messages between 21:00 and 09:00 local time (configurable) wait in an outbox until morning. A reply the owner approves long after the customer wrote counts as proactive. |
| Rate limit | 10 outbound messages per contact per hour by default, applied to every message. |
| PII redaction | Logs redact phone numbers, email addresses, and Aadhaar-format and PAN numbers. |
| Untrusted input | Customer text and tool output are wrapped as data in user turns, never put in the system prompt. Look-alike tags in customer text are neutralised. |
| Ownership checks | A customer can only see or change their own bookings, orders or shipments. "Missing" and "not yours" return the same error. |
| WhatsApp 24-hour window | Outside 24 hours since the customer's last message, the connector sends an approved template, or refuses if none is configured. |
| Email sender check | Senders are verified from your mail provider's `Authentication-Results` (DMARC or aligned DKIM). For unverified senders every action that changes anything needs the owner's approval. |
| Inbound limits | Long messages are cut to 4,000 characters, each contact gets at most 20 model runs an hour, and runs on one conversation never overlap. |
| Refusals and limits | A model refusal or a hit step limit produces a safe reply and tells the owner. |
| Audit | Each run records steps, token usage and estimated cost. Approval requests and decisions go to an audit log. |

None of this makes an LLM safe for medical, legal, tax or financial advice. The packs
are written to never give any and to hand those questions to the owner.

## Install

Requires Python 3.11 or newer, on Linux, macOS or Windows.

> [!WARNING]
> karya is not on PyPI. The `karya` package on PyPI is an unrelated project, so
> `pip install karya` installs something else. Install from GitHub as shown below.

| Route | Command |
| --- | --- |
| Latest `main` | `pip install "karya[dashboard] @ git+https://github.com/mayank-urnextdoor/karya-ai"` |
| A tagged release | `pip install "karya[dashboard] @ git+https://github.com/mayank-urnextdoor/karya-ai@v0.1.0"` |
| From a clone (development) | see [Development](#development) |

Extras: `dashboard` (the owner dashboard, Jinja2), `google` (Google Sheets and Calendar
stores), `dev` (tests and linters). The WhatsApp and email connectors need no extra
packages.

## Quickstart

```bash
python -m venv .venv && . .venv/bin/activate
pip install "karya[dashboard] @ git+https://github.com/mayank-urnextdoor/karya-ai"

karya packs list
karya simulate --pack clinic --script hinglish     # offline, no API key
karya simulate --pack clinic --script english
```

`simulate --script` replays a pack's demo offline. Set `ANTHROPIC_API_KEY` and drop
`--script`, and `karya simulate --pack clinic` turns into a live terminal chat (default
model `claude-sonnet-5-5`) that asks you for owner approvals inline.

The dashboard also has an offline demo, seeded with clinic conversations:

```bash
python -m karya.dashboard.demo     # prints a one-time sign-in token
```

To run the server (webhooks, owner API, dashboard and scheduler) for a business:

```bash
karya init --pack clinic           # writes karya.yaml and data/ to edit
export ANTHROPIC_API_KEY=...
export KARYA_ADMIN_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
karya run                          # dashboard at http://127.0.0.1:8000/dashboard/
```

`KARYA_ADMIN_TOKEN` protects the dashboard and the admin HTTP routes; without it they
return 503, and a token shorter than 24 characters is refused at startup. Repeated wrong
tokens are throttled. Approvals can also be handled from the CLI (`karya approvals list`) or over
HTTP.

On Windows PowerShell, activate the venv and set variables like this:

```powershell
python -m venv .venv; .venv\Scripts\Activate.ps1
$env:ANTHROPIC_API_KEY = "..."
$env:KARYA_ADMIN_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
karya run
```

## CLI

| Command | What it does | Main options |
| --- | --- | --- |
| `karya packs list` | List installed packs, their workflows and demo scripts | |
| `karya init --pack <name>` | Write `karya.yaml` and sample `data/` for a pack | `--dir` (default `.`), `--force` |
| `karya simulate` | Chat with a pack as a customer in the terminal; with `--script`, replay a demo offline | `--pack` (default `clinic`), `--script`, `-c/--config`, `--phone`, `--name`, `-v` |
| `karya run` | Serve webhooks, the owner API and the dashboard, and run the scheduler | `-c/--config` (default `karya.yaml`), `--host` (default `127.0.0.1`), `--port` (default `8000`), `-v` |
| `karya approvals list` | Show pending approvals | `--all` (include decided ones), `-c/--config` |
| `karya approvals approve <id>` | Approve, optionally with edited input | `--input` (JSON), `--note`, `-c/--config` |
| `karya approvals reject <id>` | Reject | `--note`, `-c/--config` |

`karya --help` and `karya <command> --help` print the same.

## Configuration

A business is described by one `karya.yaml` (written by `karya init`): the business
profile and timezone, the pack, the LLM model, storage, which connector each channel uses,
quiet hours, opt-out words and rate limits, and per workflow whether it is on and which
tools are pre-approved or always need approval. The full schema is in
[ARCHITECTURE.md](ARCHITECTURE.md#2-business-profile-and-config--karyaprofile).

Secrets come from environment variables only ([`.env.example`](.env.example)):

| Variable | Needed for |
| --- | --- |
| `ANTHROPIC_API_KEY` | live model runs (not needed for `--script` demos or tests) |
| `KARYA_ADMIN_TOKEN` | `karya run`: protects the dashboard and admin routes (24+ characters) |
| `KARYA_TRUST_PROXY` | set to `1` only behind exactly one reverse proxy that appends `X-Forwarded-For` |
| `WHATSAPP_*` | the WhatsApp connector ([setup](docs/connectors/whatsapp.md#2-environment-variables)) |
| `KARYA_EMAIL_*` | the email connector ([setup](docs/connectors/email.md)) |
| `KARYA_GOOGLE_*` | the Google Sheets and Calendar stores ([setup](docs/connectors/google.md)) |

## Connecting real channels

Out of the box, `karya run` uses in-memory fakes for every channel and store. Real
connectors are chosen per channel in `karya.yaml`; credentials come from environment
variables only and are refused if they appear in `karya.yaml`.

| Channel | Connector | Setup guide |
| --- | --- | --- |
| WhatsApp | Meta WhatsApp Cloud API: signed webhooks, 24-hour window, templates | [docs/connectors/whatsapp.md](docs/connectors/whatsapp.md) |
| Email | IMAP polling and SMTP replies with threading, standard library only | [docs/connectors/email.md](docs/connectors/email.md) |
| Google Sheets and Calendar | service-account stores (`pip install "karya[google]"`) | [docs/connectors/google.md](docs/connectors/google.md) |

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
    GATE -- read / write / pre-approved --> TOOLS[Tools]
    TOOLS --> STORES[(Sheets, Calendar<br/>in-memory or Google)]
    GATE -- send / money --> APPR[(Approvals)]
    OWNER((Owner<br/>dashboard, CLI, API)) -- approve / edit / reject --> APPR
    APPR --> TOOLS
    TOOLS & ENG --> OUT[Outbound gateway<br/>opt-out, quiet hours, rate limit]
    OUT --> WA & EM & SIM
    ENG & GATE & OUT --> DB[(SQLite<br/>runs, messages, audit, kv)]
```

Message routing tries keyword hits first, then the thread's last workflow, then an
optional intent classifier, then the pack's default workflow. Workflows are either LLM
tool-use loops or deterministic handlers (reminders, receipts); both call tools through
the same gate, so approvals and the audit log apply to both. Every contract is in
[ARCHITECTURE.md](ARCHITECTURE.md).

## Write your own pack

A pack is a Python package that exports a `Pack` object. Packs outside this repo register
through the `karya.packs` entry-point group. [PACK_AUTHORING.md](PACK_AUTHORING.md) has the
layout, a checklist (risk levels, ownership checks, idempotent scheduled jobs, English and
Hinglish demos) and the demo script format. The `clinic` pack is the reference.

## Status and limitations

This is alpha software, and the public API may change before 1.0.

Everything has been tested offline only. The Anthropic request path is unit-tested
against SDK types without calling the live API; CI has no key by design. The WhatsApp
connector is tested against Meta's published payload examples and a mock transport, email
against a scripted IMAP server and a local SMTP server, and the Google stores against an
offline HTTP emulation. None of them has talked to a live Meta app, mail provider or
Google project yet. Email supports app passwords only, so Microsoft 365 mailboxes (which
need OAuth2) do not work.

It runs as one process. Storage is SQLite, and dashboard sessions and the default fake
stores live in memory, so a restart signs the owner out and clears fake data. Costs shown
are estimates from list prices.

Nothing here is legal advice. The catalogue and pack guides point at rules to check (the
DPDP Act, WhatsApp Business policy, sector rules) and are not a compliance review.
Getting WhatsApp opt-in before the first proactive message is the business's job: karya
enforces opt-outs but cannot know whether someone opted in.

## Development

```bash
git clone https://github.com/mayank-urnextdoor/karya-ai && cd karya-ai
pip install -e ".[dev,dashboard]"
ruff check . && ruff format --check . && mypy && pytest --cov
```

All tests run offline. CI runs lint, mypy, tests and all 16 pack demos on Python 3.11, 3.12
and 3.13. See [CONTRIBUTING.md](CONTRIBUTING.md) and the [docs index](docs/index.md).

## Security

The design is in [Safety model](#safety-model) above and in
[ARCHITECTURE.md](ARCHITECTURE.md#14-security-model); the dashboard's sessions, CSRF and
CSP are in [docs/dashboard.md](docs/dashboard.md). Report vulnerabilities privately through
[GitHub private vulnerability reporting](https://github.com/mayank-urnextdoor/karya-ai/security/advisories/new),
not in a public issue.

## License

[MIT](LICENSE) (c) 2026 Mayank
