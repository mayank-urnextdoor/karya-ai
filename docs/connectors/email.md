# Email connector (IMAP + SMTP)

`karya.connectors.email_imap.ImapSmtpConnector` polls a mailbox over IMAP and replies over
SMTP. It uses only the Python standard library (`imaplib`, `smtplib`, `email`), so it needs
no extra packages. The module is named `email_imap` so it never shadows the standard
library's `email` package.

> **Testing status.** Tested offline: IMAP against a scripted in-memory server, SMTP against
> a local `aiosmtpd` server and a fake `smtplib` (for retries and STARTTLS). It has **not**
> been run against Gmail, Outlook/Microsoft 365, Zoho or any other real provider. Run a
> test mailbox before you point it at the business's real inbox.

## Environment variables

| variable | required | default |
| --- | --- | --- |
| `KARYA_EMAIL_IMAP_HOST` | yes | |
| `KARYA_EMAIL_SMTP_HOST` | yes | |
| `KARYA_EMAIL_USERNAME` | yes | login for IMAP (and SMTP unless overridden) |
| `KARYA_EMAIL_PASSWORD` | yes | use an app password, never the account password |
| `KARYA_EMAIL_FROM` | no | the username |
| `KARYA_EMAIL_FROM_NAME` | no | the business name from `karya.yaml` |
| `KARYA_EMAIL_IMAP_PORT` / `_IMAP_SECURITY` | no | `993` / `ssl` (`starttls` and `none` also accepted) |
| `KARYA_EMAIL_SMTP_PORT` / `_SMTP_SECURITY` | no | `587` / `starttls` (`ssl` for port 465) |
| `KARYA_EMAIL_SMTP_USERNAME` / `_SMTP_PASSWORD` | no | the IMAP credentials |
| `KARYA_EMAIL_MAILBOX` | no | `INBOX` |
| `KARYA_EMAIL_POLL_SECONDS` | no | `60` |
| `KARYA_EMAIL_TRUSTED_AUTHSERV_IDS` | no | none; comma-separated, same as `trusted_authserv_ids` below |

```yaml
connectors:
  email:
    provider: imap_smtp            # default: fake
    poll_seconds: 60
    default_subject: "A message from Sharma Clinic"
    trusted_authserv_ids: [mx.google.com]   # your provider's authserv-id, see below
    require_authenticated_sender: true      # default
```

Credentials are refused if they appear in `karya.yaml`.

Provider notes (not verified live): Gmail needs 2-step verification and an
[app password](https://support.google.com/accounts/answer/185833) (`imap.gmail.com`,
`smtp.gmail.com:587`). Microsoft 365 has turned off basic authentication for IMAP, so this
connector does not work with Microsoft 365 mailboxes; it would need OAuth2 (XOAUTH2), which
is not implemented. Zoho Mail and most cPanel/hosting mailboxes accept app passwords.

## How inbound works

1. Every `poll_seconds` the connector logs in, selects the mailbox and runs
   `UID SEARCH UNSEEN UNKEYWORD $KaryaFailed` (at most 25 messages per poll).
2. Each message is fetched with `BODY.PEEK[]`, so it is **not** marked read yet.
3. The text is extracted: the `text/plain` part, or the HTML part with tags, `<style>`,
   `<blockquote>` and Gmail quote blocks removed. Quoted replies are stripped: `>` lines,
   "On ... wrote:" (including Gmail's two-line form), `-----Original Message-----`,
   Outlook `From:/Sent:/To:` header blocks, the `-- ` signature delimiter and
   "Sent from my iPhone". Attachments are listed by name and type; their content is not
   stored.
4. Auto-replies, bounces and list mail (`Auto-Submitted`, `Precedence: bulk/list/junk`,
   `List-Id`, `X-Autoreply`, `mailer-daemon`, `noreply`) and mail from the business's own
   address are skipped, so the agent never gets into a loop with another robot.
5. The event goes to the engine, and then the batch is marked `\Seen`. Message-IDs are
   remembered in the database, so a message that turns up unread again is not processed
   twice.
6. Headers are parsed defensively: a hostile header (for example a display name that
   decodes to a line break) falls back to its raw, single-line value instead of failing
   the whole message. If a message still cannot be processed, it is flagged with the IMAP
   keyword `$KaryaFailed`, left unread for you to look at, recorded in the audit log as
   `email.unprocessable` and never fetched again. Servers that do not allow custom
   keywords get `\Seen` instead. Either way a batch of bad mail can never block the
   messages behind it.

## Sender authentication

Anyone can put any address in `From:`. Packs decide what a customer may see or change by
that address (cancel *their* booking), so a forged `From:` must not be enough to act. Your
mail provider checks SPF, DKIM and DMARC when the mail arrives and writes the verdict into
an `Authentication-Results` header (RFC 8601), for example:

```text
Authentication-Results: mx.google.com;
       dkim=pass header.i=@example.com header.s=s1;
       spf=pass smtp.mailfrom=priya@example.com;
       dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=example.com
```

The first word, `mx.google.com`, is the **authserv-id**. A sender can write a header like
this into their own mail, so karya only trusts headers whose authserv-id you list in
`trusted_authserv_ids`, and only the first such header in the message (your provider adds
its header on top of anything that came with the mail). A mail counts as verified when
that header says `dmarc=pass` (for the `From:` domain) or `dkim=pass` with a signing domain
(`header.d` / `header.i`) aligned with the `From:` domain.

To find your provider's authserv-id, open "Show original" / "View source" on a mail that
arrived in the mailbox and look at the topmost `Authentication-Results:` line. Gmail and
Google Workspace use `mx.google.com`; Zoho uses `mx.zohomail.com` or similar; check your
own mailbox rather than copying these. Only use a provider that adds this header and
removes or overrides copies that came with the mail; most large providers do.

With `require_authenticated_sender: true` (the default), an unverified mail still reaches
the agent, which can read and answer (replies always go to the `From:` address, so a forger
does not receive them), but the event carries `sender_verified=False` and **every
`write`, `send` or `money` tool call in that run needs the owner's approval**, even ones a
workflow normally auto-approves. The approval summary starts with `[sender not verified]`.
If `trusted_authserv_ids` is empty, no mail can be verified and the connector logs a
warning at start. Set `require_authenticated_sender: false` only for a mailbox where you
accept that risk (for example an internal test inbox).

## Threading

`Event.thread_id` is `email:<root Message-ID>`. The root is the first ID in `References`,
else `In-Reply-To`, else the message's own ID, so every reply in a conversation shares one
karya thread and conversation history.

Those headers are written by the sender, so anyone can claim to be replying to someone
else's conversation. A thread therefore belongs to the address that started it: mail from
a different address on the same root gets its own thread, `email:<root Message-ID>#<sender>`,
and never sees the original conversation or takes over its replies. As a second layer the
engine only puts messages from or to the current contact into the model's history.

For each thread the connector stores the subject, the latest Message-ID and the
`References` chain in the database. A reply sent on that thread gets:

- `In-Reply-To: <latest message id>`
- `References: <chain> <latest message id>`
- `Subject: Re: <original subject>` (unless the tool passes a subject)
- a fresh `Message-ID` on the sender's domain, also added to the chain.

Proactive emails (reminders) that are not part of a thread use `default_subject`. Outbound
mail carries `Auto-Submitted: auto-replied` or `auto-generated` (RFC 3834), so other
well-behaved auto-responders do not answer it.

## Sending and errors

SMTP uses STARTTLS on 587 by default, or implicit TLS with `smtp_security: ssl` on 465.
Certificates are verified with the system trust store. Connection drops and `4xx` replies
are retried with backoff (3 retries); `5xx` replies (unknown mailbox, rejected as spam) are
returned as `SendReceipt(ok=False, error="smtp 550: ...")`. Passwords are never part of
error messages or logs.

## Limitations

- Polling, not IMAP IDLE: replies arrive up to `poll_seconds` late.
- No OAuth2 (Gmail/Microsoft XOAUTH2); app passwords only.
- Plain-text replies only (no HTML or attachments outbound).
- One mailbox per connector.
