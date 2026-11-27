# Owner dashboard

A small web dashboard for the business owner: approve what the assistant wants to send,
read conversations and reply yourself, see what ran and what it cost, switch workflows on
and off, and try the bot as a customer. It is server-rendered (FastAPI + Jinja2 + HTMX),
works on a phone, follows the system light/dark setting, and needs no JavaScript build.

![Approvals on desktop](images/dashboard-approvals.png)

## Run it

```bash
pip install "karya[dashboard]"
export KARYA_ADMIN_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
karya run                      # then open http://127.0.0.1:8000/dashboard/
```

On Windows PowerShell set the token with `$env:KARYA_ADMIN_TOKEN = "..."`. A token
shorter than 24 characters is refused at start-up (`karya run` exits with an error).

Try it offline with sample clinic data (no API key, scripted model turns, illustrative
token counts):

```bash
python -m karya.dashboard.demo   # prints a one-time sign-in token
```

`create_app(engine, admin_token=..., dashboard=False)` leaves the dashboard out. Without
Jinja2 installed it is skipped automatically and the JSON owner API keeps working.

## Pages

| Page | Route | What it does |
| --- | --- | --- |
| Approvals (home) | `GET /dashboard/` | Pending approvals as cards: who, which workflow, what the customer wrote, the proposed message as a chat bubble, a risk badge. **Approve**, **Edit** (message textarea; all fields as JSON under "Advanced") or **Reject** with a note. Updates in place; the count in the nav refreshes every 30 s. |
| | `POST /dashboard/approvals/{id}/approve` `/edit` `/reject` | Calls `Engine.approve` / `Engine.reject` (actor `owner:dashboard`), so the tool really runs or is discarded. |
| Conversations | `GET /dashboard/conversations` | Threads with channel, last message, opted-out and waiting badges. |
| Thread | `GET /dashboard/conversations/{thread_id}` | Messages, each agent run's tool steps collapsed, and a reply box. |
| | `POST /dashboard/reply/{thread_id}` | Sends through `OutboundGateway` with `proactive="auto"`, the same rule as approved replies: a reply within `compliance.reactive_window_minutes` (default 60) of the customer's last message is reactive; anything later is proactive, so quiet hours queue it. Nothing is sent to an opted-out customer. |
| Activity: runs | `GET /dashboard/runs` | Recent runs with status, steps, tokens and estimated cost. |
| Activity: audit | `GET /dashboard/audit?action=approval.&actor=owner:dashboard` | Audit log, newest first, filterable by kind and actor. |
| Workflows | `GET /dashboard/workflows` | Per pack: trigger in plain words, what it asks you about first and what it does on its own, next scheduled run, on/off switch. |
| | `POST /dashboard/workflows/{name}/toggle` | `Engine.set_workflow_enabled`; persisted, takes effect immediately. |
| Try the bot | `GET/POST /dashboard/simulator` | Chat as a test customer through the `simulator` connector against the running engine. |
| Settings | `GET /dashboard/settings` | Read-only business profile, hours, messaging rules, channels, model. |
| Sign in/out | `GET/POST /dashboard/login`, `POST /dashboard/logout` | |

Every form also works without JavaScript (plain POST and redirect).

## Security

* **No token, no dashboard.** If `KARYA_ADMIN_TOKEN` is unset the dashboard shows setup
  instructions and refuses to sign anyone in (HTTP 503), like the JSON admin API.
* **Login** compares the token in constant time. Failed sign-ins and failed bearer
  tokens on the JSON admin API share one throttle (`karya.security.FailureLimiter`): five
  failures in five minutes from one client block that client, and 100 failures from all
  clients together block everyone for the rest of the window (HTTP 429). Successes,
  failures and throttling are written to the audit log (never the token).
* **Behind a reverse proxy** every request comes from the proxy's address, so by default
  one client's mistakes throttle everybody. Set `KARYA_TRUST_PROXY=1` to key the throttle
  by the last `X-Forwarded-For` entry, the one your proxy appends. Only do this when karya
  is reachable *only* through that proxy (bound to `127.0.0.1` or firewalled): otherwise a
  client can send its own `X-Forwarded-For` and pick a fresh key for every guess. The
  global cap is what bounds guessing in that case; its cost is that a determined attacker
  can make sign-in unavailable for a few minutes (the CLI still works). With a 24+
  character random token, guessing is hopeless anyway.
* **Session**: a random server-side session id in a cookie signed with HMAC-SHA256 (key
  derived from the admin token, so rotating the token signs everyone out). The cookie is
  `HttpOnly`, `SameSite=Strict`, `Path=/dashboard`, `Secure` over HTTPS, and expires
  after 12 hours. Sessions live in memory: a restart signs everyone out.
* **CSRF**: every POST needs the session's CSRF token (hidden field, or the
  `X-CSRF-Token` header HTMX sends), and a cross-site `Origin` is rejected. The login form
  uses a double-submit cookie. Only `application/x-www-form-urlencoded` bodies up to 64 KB
  are accepted.
* **Secret comparisons** (admin token, cookie signature, CSRF tokens, the WhatsApp
  webhook signature) use `karya.security.constant_time_equals`, which compares UTF-8
  bytes, so a non-ASCII header, cookie or form value is simply rejected (401/403), never a
  500.
* **Headers**: a strict Content-Security-Policy (`script-src 'self'`, no inline script or
  style, `frame-ancestors 'none'`), `nosniff`, `Referrer-Policy: same-origin`,
  `Cache-Control: no-store`. HTMX is vendored (`static/htmx.min.js`, 2.0.4, 0BSD licence in
  `static/htmx.LICENSE`) with `eval` disabled.
* Customer text is untrusted and always rendered through Jinja2 autoescaping.

`GET /health` is public but only says `{"status": "ok"}`; `GET /health/details`
(admin token) lists the business, packs and workflows. Server logs, including uvicorn's
access log, have phone numbers, emails and ID numbers masked.

Put karya behind HTTPS (a reverse proxy such as Caddy or nginx) before exposing it beyond
`127.0.0.1`.

## Workflow switch (core)

`Engine.set_workflow_enabled(name, enabled, *, actor="owner")`,
`Engine.is_workflow_enabled(name)` and `Engine.disabled_workflows()` store the switched-off
set in the `core` KV namespace (`workflows.disabled`). The router consults it on every
lookup, so a disabled workflow is skipped for keyword, sticky, intent and default routing,
domain events and the scheduler. Pending approvals from it can still be decided. This is
separate from `workflows: {name: {enabled: false}}` in `karya.yaml`, which keeps a
workflow from loading at all.
