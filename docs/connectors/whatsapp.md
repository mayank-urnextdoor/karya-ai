# WhatsApp Cloud API connector

`karya.connectors.whatsapp.WhatsAppCloudConnector` replaces the recording fake with Meta's
WhatsApp Cloud API (Graph API, default version `v26.0`). It needs no extra packages: it uses
`httpx` and FastAPI, which karya already depends on.

> **Testing status.** The connector is tested offline only: webhook payloads are built from
> Meta's published examples and Graph API calls go to a mock transport. It has **not** been
> run against a live Meta app, a real phone number or real template approvals. Check the
> first real conversations closely and read the audit log (`whatsapp.status.*` entries).

## 1. Set up the Meta app

1. Create a Meta Business portfolio and verify the business (needed for production
   volume and display-name approval).
2. In [Meta for Developers](https://developers.facebook.com/apps) create an app of type
   **Business** and add the **WhatsApp** product.
3. Under *WhatsApp > API Setup* add and verify the business phone number. Note the
   **Phone number ID** (not the phone number itself).
4. Create a **System User** in Business Settings, give it the app and the WhatsApp
   Business Account with full control, and generate a **permanent access token** with
   `whatsapp_business_messaging` and `whatsapp_business_management`. The temporary token
   on the API Setup page expires after 24 hours.
5. Copy the **App secret** from *App settings > Basic*. It signs every webhook.
6. Choose a long random **verify token** (any string; you type it into Meta and into
   your environment).

## 2. Environment variables

| variable | required | notes |
| --- | --- | --- |
| `WHATSAPP_PHONE_NUMBER_ID` | yes | the sender's phone number ID |
| `WHATSAPP_ACCESS_TOKEN` | yes | system-user token; never logged |
| `WHATSAPP_APP_SECRET` | yes | verifies `X-Hub-Signature-256` |
| `WHATSAPP_VERIFY_TOKEN` | yes | echoed back during webhook verification |
| `WHATSAPP_API_VERSION` | no | default `v26.0` |

Secrets are refused if they appear in `karya.yaml`.

## 3. karya.yaml

```yaml
connectors:
  whatsapp:
    provider: cloud_api          # default: fake
    templates:                   # approved templates by message type
      default:                   # used for any send outside the 24-hour window
        name: karya_update
        language: en
        body_params: ["{name}", "{text}"]
      appointment_reminder:      # key = the message_type a pack sends with
        name: appointment_reminder
        language: en
        body_params: ["{name}", "{text}"]
      marketing:
        name: we_miss_you
        language: en
        body_params: ["{name}"]
```

Template keys are **message types**. Every proactive send in the built-in packs carries one
(`OutboundGateway.send(..., message_type=...)`, or `message_type` in the `send_message`
tool input), and it reaches the connector as `OutboundMessage.metadata["message_type"]`:

| message type | sent by |
| --- | --- |
| `appointment_reminder` | clinic, salon and real_estate reminders |
| `feedback_request` | clinic feedback, salon review requests |
| `fee_reminder` | coaching fee reminders |
| `payment_reminder` | ca_firm invoice follow-ups |
| `deadline_reminder` | ca_firm deadline reminders |
| `order_update` | restaurant order confirmations |
| `delivery_update` | logistics failed-delivery / reschedule requests |
| `back_in_stock` | retail back-in-stock messages |
| `review_reply` | restaurant replies to private reviews |
| `announcement` | coaching batch announcements |
| `staff_update` | logistics rider digests and POD requests, coaching doubts to teachers |
| `marketing` | salon rebooking nudges, real_estate follow-ups |
| `owner_alert` | owner notifications (approvals needed, alerts) |

The full list with descriptions is `karya.outbound.MESSAGE_TYPES`. A type without a
configured template falls back to `default`.

`body_params` fills the template's `{{1}}`, `{{2}}`, ... in order: `{text}` is the outbound
text, `{name}` is the contact's name, anything else is read from
`OutboundMessage.metadata`. Newlines and runs of spaces are collapsed because Meta rejects
them inside template variables.

## 4. Webhook

`karya run` mounts the connector at **`https://<your-host>/webhooks/whatsapp`**. In the app's
*WhatsApp > Configuration* page set that as the callback URL with your verify token, then
subscribe to the **messages** field. The URL must be public HTTPS (use a reverse proxy, or
a tunnel such as `cloudflared` while testing).

- `GET` answers Meta's handshake only if `hub.mode=subscribe` and the verify token matches.
- `POST` verifies `X-Hub-Signature-256` (HMAC-SHA256 of the raw body with the app secret,
  constant-time compare). Missing or wrong signatures get `401` and are never parsed.
- The response is sent before the engine finishes (events are dispatched as tasks), so
  slow LLM runs do not make Meta retry. Retried deliveries are de-duplicated by message ID,
  persisted in the database so a restart does not reprocess them.
- At most `max_concurrent_events` (default 8, set it under `connectors.whatsapp`) events
  are processed at once; the rest wait their turn. The engine also handles one message at
  a time per conversation, and applies the per-contact limits in `compliance`
  (`max_inbound_chars`, `max_inbound_runs_per_contact_per_hour`; ARCHITECTURE.md
  section 14).

Inbound handling:

| WhatsApp type | becomes |
| --- | --- |
| `text` | `Event.text` |
| `interactive` (`button_reply`, `list_reply`) | the reply title; id in `raw.reply_id` |
| `button` (template quick reply) | the button text; payload in `raw.button_payload` |
| `image`, `audio`, `video`, `document`, `sticker` | an `Attachment` with `url="whatsapp-media:<media id>"`; caption as text. Media is not downloaded. |
| `location` | an `Attachment(kind="location", url="geo:lat,lng")` |
| `unsupported`, `reaction`, others | skipped, audited as `whatsapp.skipped` |

Statuses (`sent`, `delivered`, `read`, `failed`) are written to the audit log as
`whatsapp.status.<status>` with the message ID, the last 4 digits of the recipient and any
error codes.

Senders that WhatsApp identifies only by a business-scoped user ID (users with a username
who have not shared their number with you) are skipped, because karya identifies contacts
by phone number. Supporting them needs a change to `Contact`.

## 5. The 24-hour window and templates

WhatsApp allows free-form messages only within **24 hours of the customer's last message**.
The connector checks the last inbound WhatsApp message for the contact in karya's database
(5 minutes of margin by default) and:

- inside the window, sends the text as a normal message;
- outside it, sends the template for `metadata.message_type` (or `default`);
- with no template configured, returns `SendReceipt(ok=False, error="outside_24h_window: ...")`
  without calling Meta. The gateway records it as a failed send.

`OutboundMessage.template` forces a template even inside the window. Proactive workflows
(reminders, feedback requests) usually run outside the window, so **configure a `default`
template before going live**.

Templates are created under *WhatsApp Manager > Message templates* and need Meta's
approval, which takes minutes to a day. Pick the **Utility** category for appointment
reminders and confirmations. Meta often rejects templates that are only a variable
(`{{1}}`), so write real surrounding text, for example: *"Hello {{1}}, an update from Sharma
Clinic: {{2}}"*. Marketing templates are charged at a higher rate and need marketing
opt-in.

## 6. Opt-in

WhatsApp Business policy requires the customer's **opt-in before you message them first**
(a checkbox on a booking form, a "message us" link they used, a signed register at the
front desk). karya's gateway enforces opt-out keywords (`STOP`, `band karo`, ...) and quiet
hours, but it cannot know whether someone opted in to begin with. Only send proactive
messages to contacts who did, and keep a record of how they opted in.

## 7. Errors and retries

- HTTP 429, 5xx, network errors and the Graph throttling codes `4`, `80007`, `130429`,
  `131056` are retried with exponential backoff and jitter (3 retries by default; a
  `Retry-After` header is respected, capped at 60 s).
- Other 4xx errors (invalid number, template parameter mismatch, expired token `190`) are
  not retried. The receipt error reads like
  `whatsapp http 400 code=131026: Message undeliverable`.
- Text longer than 4096 characters is cut to the API limit.
