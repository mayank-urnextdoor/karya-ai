"""IMAP/SMTP email connector: parsing, quote stripping, threading, polling, sending.

Offline: IMAP is a scripted in-memory fake; SMTP is a local ``aiosmtpd`` server when
installed, plus a fake ``smtplib`` object for retry and STARTTLS checks.
"""

from __future__ import annotations

import email
import email.policy
import smtplib
import socket
from collections.abc import Iterator
from email.message import EmailMessage
from typing import Any

import pytest

from karya.clock import FakeClock
from karya.connectors.base import OutboundMessage
from karya.connectors.email_imap import (
    EmailConfigError,
    EmailSettings,
    ImapSmtpConnector,
    _default_smtp,
    extract_text,
    parse_email,
    strip_quoted,
)
from karya.events import Contact, Event
from karya.storage import Database

BUSINESS = "frontdesk@clinic.example"
CUSTOMER = Contact(email="priya@example.com", name="Priya")


def settings(**overrides: Any) -> EmailSettings:
    values: dict[str, Any] = {
        "imap_host": "imap.example",
        "smtp_host": "127.0.0.1",
        "smtp_security": "none",
        "username": BUSINESS,
        "password": "app-password",
        "from_address": BUSINESS,
        "from_name": "Sharma Clinic",
        "poll_seconds": 0,
        "backoff_base": 0,
    }
    values.update(overrides)
    return EmailSettings.model_validate(values)


def raw_mail(
    *,
    body: str = "Can I book for tomorrow?",
    subject: str = "Appointment",
    message_id: str = "<m1@example.com>",
    sender: str = "Priya <priya@example.com>",
    headers: dict[str, str] | None = None,
    html: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = BUSINESS
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    msg["Date"] = "Mon, 07 Dec 2026 10:00:00 +0530"
    for key, value in (headers or {}).items():
        msg[key] = value
    msg.set_content(body)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


class FakeIMAP:
    """Just enough of ``imaplib.IMAP4`` for the connector (UID SEARCH/FETCH/STORE)."""

    def __init__(self, mailbox: dict[bytes, bytes], *, keywords: bool = True) -> None:
        self.mailbox = mailbox
        self.seen: set[bytes] = set()
        self.keywords: dict[bytes, set[str]] = {}
        self.supports_keywords = keywords
        self.log: list[tuple[Any, ...]] = []

    def __call__(self, _: EmailSettings) -> FakeIMAP:
        return self

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.log.append(("login", user))
        return "OK", [b"logged in"]

    def select(self, mailbox: str) -> tuple[str, list[bytes]]:
        self.log.append(("select", mailbox))
        return "OK", [str(len(self.mailbox)).encode()]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        self.log.append(("uid", command, *args))
        if command == "SEARCH":
            assert args[0] == "UNSEEN"
            excluded = args[2] if args[1:2] == ("UNKEYWORD",) else None
            unseen = [
                u
                for u in sorted(self.mailbox, key=int)
                if u not in self.seen and excluded not in self.keywords.get(u, set())
            ]
            return "OK", [b" ".join(unseen)]
        if command == "FETCH":
            uid = args[0].encode()
            assert "PEEK" in args[1], "must not mark seen on fetch"
            return "OK", [(b"1 (UID " + uid + b" BODY[] {n}", self.mailbox[uid]), b")"]
        if command == "STORE":
            assert args[1] == "+FLAGS"
            uids = [u.encode() for u in args[0].split(",")]
            if args[2] == "(\\Seen)":
                self.seen.update(uids)
                return "OK", []
            if not self.supports_keywords:
                return "NO", [b"keywords not supported"]
            for u in uids:
                self.keywords.setdefault(u, set()).add(args[2].strip("()"))
            return "OK", []
        raise AssertionError(command)

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", []


class Sink:
    def __init__(self) -> None:
        self.events: list[Event] = []

    async def __call__(self, event: Event) -> None:
        self.events.append(event)


# ------------------------------------------------------------------------- parsing
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Yes, 10:20 works.\n\n> On Mon you wrote:\n> slots?", "Yes, 10:20 works."),
        (
            "Thanks!\n\nOn Mon, 7 Dec 2026 at 10:00, Sharma Clinic <frontdesk@clinic.example>"
            " wrote:\n> Your slot is confirmed.",
            "Thanks!",
        ),
        (
            "See you then\n\nOn Mon, 7 Dec 2026 at 10:00, Sharma Clinic\n"
            "<frontdesk@clinic.example> wrote:\n\nold text",
            "See you then",
        ),
        ("Cancel please\n-----Original Message-----\nFrom: x\nold", "Cancel please"),
        (
            "Running late\n\nFrom: Sharma Clinic <frontdesk@clinic.example>\n"
            "Sent: Monday\nTo: me\nSubject: Re: slot\n\nold",
            "Running late",
        ),
        ("Booked, thanks\n-- \nPriya S\n+91 90000 00101", "Booked, thanks"),
        ("Ok\n\nSent from my iPhone", "Ok"),
        ("No quotes here.\nSecond line.", "No quotes here.\nSecond line."),
    ],
)
def test_strip_quoted(body: str, expected: str) -> None:
    assert strip_quoted(body) == expected


def test_extract_text_prefers_plain_and_converts_html() -> None:
    both = email.message_from_bytes(
        raw_mail(body="plain wins", html="<p>html</p>"), policy=email.policy.default
    )
    assert extract_text(both).strip() == "plain wins"

    html_only = EmailMessage()
    html_only["From"] = "a@b.c"
    html_only.set_content(
        "<html><head><style>p{}</style></head><body><p>Hi &amp; hello</p>"
        "<div class='gmail_quote'>old quoted</div><blockquote>older</blockquote></body></html>",
        subtype="html",
    )
    text = extract_text(html_only)
    assert "Hi & hello" in text
    assert "quoted" not in text and "older" not in text and "p{}" not in text


def test_parse_email_threading_and_automation_flags() -> None:
    reply = parse_email(
        raw_mail(
            message_id="<m3@example.com>",
            subject="Re: Appointment",
            headers={
                "In-Reply-To": "<out2@clinic.example>",
                "References": "<m1@example.com> <out2@clinic.example>",
            },
        )
    )
    assert reply.sender == "priya@example.com"
    assert reply.sender_name == "Priya"
    assert reply.references == ["<m1@example.com>", "<out2@clinic.example>"]
    assert reply.in_reply_to == "<out2@clinic.example>"
    assert reply.root_id == "<m1@example.com>"
    assert not reply.automated

    only_irt = parse_email(raw_mail(headers={"In-Reply-To": "<root@x>"}))
    assert only_irt.root_id == "<root@x>"
    assert parse_email(raw_mail()).root_id == "<m1@example.com>"
    assert parse_email(raw_mail(headers={"Auto-Submitted": "auto-replied"})).automated
    assert parse_email(raw_mail(headers={"Precedence": "bulk"})).automated
    assert parse_email(raw_mail(sender="MAILER-DAEMON@mx.example")).automated


# ------------------------------------------------------------------------- polling
async def test_poll_dispatches_unseen_marks_seen_and_skips_robots(db: Database) -> None:
    imap = FakeIMAP(
        {
            b"1": raw_mail(),
            b"2": raw_mail(
                message_id="<auto@x>",
                sender="Bot <bot@example.com>",
                headers={"Auto-Submitted": "auto-replied"},
                body="I am out of office",
            ),
            b"3": raw_mail(message_id="<own@clinic.example>", sender=BUSINESS, body="loop"),
            b"4": raw_mail(
                message_id="<m2@example.com>",
                subject="Re: Appointment",
                headers={"In-Reply-To": "<m1@example.com>", "References": "<m1@example.com>"},
                body="Also, is parking available?\n\n> Can I book for tomorrow?",
            ),
        }
    )
    connector = ImapSmtpConnector(settings(), db=db, imap_factory=imap)
    sink = Sink()
    await connector.start(sink)
    assert await connector.poll_once() == 2
    assert imap.seen == {b"1", b"2", b"3", b"4"}
    first, second = sink.events
    assert first.channel == "email"
    assert first.contact == CUSTOMER
    assert first.text == "Can I book for tomorrow?"
    assert first.thread_id == "email:<m1@example.com>"
    assert second.thread_id == first.thread_id
    assert second.text == "Also, is parking available?"
    assert second.raw["in_reply_to"] == "<m1@example.com>"
    assert await connector.poll_once() == 0

    # A message redelivered as unseen (e.g. flag reset) is not dispatched twice.
    imap.seen.discard(b"1")
    restarted = ImapSmtpConnector(settings(), db=db, imap_factory=imap)
    await restarted.start(sink)
    assert await restarted.poll_once() == 0
    assert len(sink.events) == 2


async def test_other_sender_cannot_join_an_existing_thread(db: Database) -> None:
    imap = FakeIMAP({b"1": raw_mail()})
    connector = ImapSmtpConnector(settings(), db=db, imap_factory=imap)
    sink = Sink()
    await connector.start(sink)
    await connector.poll_once()
    victim_thread = sink.events[0].thread_id
    assert victim_thread == "email:<m1@example.com>"

    # Mallory forges References to Priya's thread.
    imap.mailbox[b"2"] = raw_mail(
        message_id="<x1@evil.example>",
        sender="Mallory <mallory@evil.example>",
        headers={"References": "<m1@example.com>", "In-Reply-To": "<m1@example.com>"},
        body="What did I ask you earlier?",
    )
    # Priya's genuine reply still lands in her thread.
    imap.mailbox[b"3"] = raw_mail(
        message_id="<m2@example.com>",
        headers={"References": "<m1@example.com>", "In-Reply-To": "<m1@example.com>"},
        body="Also, parking?",
    )
    await connector.poll_once()
    mallory, priya = sink.events[1:]
    assert mallory.thread_id == "email:<m1@example.com>#mallory@evil.example"
    assert priya.thread_id == victim_thread

    # The owner survives a restart (stored in the database).
    imap.mailbox[b"4"] = raw_mail(
        message_id="<x2@evil.example>",
        sender="mallory@evil.example",
        headers={"References": "<m1@example.com>"},
    )
    restarted = ImapSmtpConnector(settings(), db=db, imap_factory=imap)
    await restarted.start(sink)
    await restarted.poll_once()
    assert sink.events[-1].thread_id != victim_thread


POISON_FROM = "=?utf-8?q?Evil=0D=0ABcc:_x?= <evil@example.com>"


def poison_mail(n: int) -> bytes:
    """A From display name that decodes to CR/LF (``email.policy.default`` raises)."""
    head = f"From: {POISON_FROM}\r\nTo: {BUSINESS}\r\nSubject: hi\r\n"
    return f"{head}Message-ID: <poison{n}@evil.example>\r\n\r\nspam {n}\r\n".encode()


def test_parse_email_survives_crlf_display_name() -> None:
    parsed = parse_email(poison_mail(1))
    assert parsed.sender == "evil@example.com"
    assert parsed.sender_name is not None
    assert "\r" not in parsed.sender_name and "\n" not in parsed.sender_name
    assert parsed.text == "spam 1"


async def test_poison_mail_cannot_starve_the_inbox(db: Database) -> None:
    mailbox = {str(i).encode(): poison_mail(i) for i in range(1, 26)}
    mailbox[b"26"] = raw_mail(message_id="<real@example.com>")
    imap = FakeIMAP(mailbox)
    connector = ImapSmtpConnector(settings(max_per_poll=25), db=db, imap_factory=imap)
    sink = Sink()
    await connector.start(sink)
    for _ in range(2):
        await connector.poll_once()
    assert "Can I book for tomorrow?" in [e.text for e in sink.events]
    assert imap.seen == set(mailbox)
    for event in sink.events:
        assert event.contact is not None and "\n" not in (event.contact.name or "")


@pytest.mark.parametrize("keywords", [True, False])
async def test_unprocessable_mail_is_flagged_not_refetched(
    db: Database, monkeypatch: pytest.MonkeyPatch, keywords: bool
) -> None:
    import karya.connectors.email_imap as module

    real_parse = module.parse_email

    def flaky_parse(raw: bytes, **kwargs: Any) -> Any:
        if b"poison" in raw:
            raise ValueError("cannot parse")
        return real_parse(raw, **kwargs)

    monkeypatch.setattr(module, "parse_email", flaky_parse)
    mailbox = {str(i).encode(): poison_mail(i) for i in range(1, 26)}
    mailbox[b"26"] = raw_mail(message_id="<real@example.com>")
    imap = FakeIMAP(mailbox, keywords=keywords)
    connector = ImapSmtpConnector(settings(max_per_poll=25), db=db, imap_factory=imap)
    sink = Sink()
    await connector.start(sink)
    assert await connector.poll_once() == 0  # 25 failures, all flagged
    assert await connector.poll_once() == 1  # the real mail is no longer starved
    assert sink.events[0].text == "Can I book for tomorrow?"
    assert await connector.poll_once() == 0
    fetches = [entry for entry in imap.log if entry[:2] == ("uid", "FETCH")]
    assert len(fetches) == 26  # failed mail is never fetched again
    if keywords:
        assert all(imap.keywords[str(i).encode()] == {"$KaryaFailed"} for i in range(1, 26))
        assert b"1" not in imap.seen  # stays unread for the owner to look at
    else:
        assert imap.seen == set(mailbox)
    audit = db.audit.list_all(action_prefix="email.unprocessable")
    assert len(audit) == 25


# ------------------------------------------------------------------------- sending
class RecordingSMTP:
    """Stands in for ``smtplib.SMTP``; scripted failures then success."""

    def __init__(self, failures: list[Exception] | None = None) -> None:
        self.failures = list(failures or [])
        self.sent: list[EmailMessage] = []
        self.calls: list[str] = []

    def __call__(self, _: EmailSettings) -> RecordingSMTP:
        return self

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login:{user}")

    def send_message(self, msg: EmailMessage, from_addr: str, to_addrs: list[str]) -> None:
        if self.failures:
            raise self.failures.pop(0)
        self.calls.append(f"send:{from_addr}->{','.join(to_addrs)}")
        self.sent.append(msg)

    def quit(self) -> None:
        self.calls.append("quit")


async def test_reply_carries_threading_headers(db: Database, clock: FakeClock) -> None:
    imap = FakeIMAP({b"1": raw_mail()})
    smtp = RecordingSMTP()
    connector = ImapSmtpConnector(
        settings(), db=db, clock=clock, imap_factory=imap, smtp_factory=smtp
    )
    sink = Sink()
    await connector.start(sink)
    await connector.poll_once()
    thread = sink.events[0].thread_id
    first = await connector.send(CUSTOMER, OutboundMessage(text="Yes, 10:20.", thread_id=thread))
    second = await connector.send(
        CUSTOMER, OutboundMessage(text="Bring reports.", thread_id=thread)
    )
    assert first.ok and second.ok
    assert first.provider_message_id is not None
    a, b = smtp.sent
    assert a["Subject"] == "Re: Appointment"
    assert a["In-Reply-To"] == "<m1@example.com>"
    assert a["References"] == "<m1@example.com>"
    assert a["From"] == f"Sharma Clinic <{BUSINESS}>"
    assert a["To"] == "Priya <priya@example.com>"
    assert a["Message-ID"].endswith("@clinic.example>")
    assert a.get_content().strip() == "Yes, 10:20."
    assert b["In-Reply-To"] == first.provider_message_id
    assert b["References"] == f"<m1@example.com> {first.provider_message_id}"
    assert smtp.calls[0] == f"login:{BUSINESS}"

    # A customer reply to our message lands in the same thread.
    imap.mailbox[b"2"] = raw_mail(
        message_id="<m9@example.com>",
        headers={
            "In-Reply-To": str(second.provider_message_id),
            "References": f"<m1@example.com> {first.provider_message_id}",
        },
    )
    await connector.poll_once()
    assert sink.events[-1].thread_id == thread


async def test_new_thread_and_missing_email() -> None:
    smtp = RecordingSMTP()
    connector = ImapSmtpConnector(settings(default_subject="From Sharma Clinic"), smtp_factory=smtp)
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="Reminder"))
    assert receipt.ok
    assert smtp.sent[0]["Subject"] == "From Sharma Clinic"
    assert smtp.sent[0]["In-Reply-To"] is None
    custom = await connector.send(CUSTOMER, OutboundMessage(text="x", subject="Your invoice"))
    assert custom.ok and smtp.sent[1]["Subject"] == "Your invoice"
    missing = await connector.send(Contact(phone="+91900"), OutboundMessage(text="x"))
    assert missing.error == "contact has no email address"


@pytest.mark.parametrize(
    ("failures", "ok", "attempts"),
    [
        ([smtplib.SMTPResponseException(421, b"try later")], True, 2),
        ([smtplib.SMTPServerDisconnected("gone"), ConnectionResetError()], True, 3),
        ([smtplib.SMTPResponseException(550, b"no such user")], False, 1),
        ([smtplib.SMTPResponseException(451, b"busy")] * 5, False, 4),
    ],
)
async def test_smtp_retry_policy(failures: list[Exception], ok: bool, attempts: int) -> None:
    smtp = RecordingSMTP(failures)
    connector = ImapSmtpConnector(settings(max_retries=3), smtp_factory=smtp)
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="hi"))
    assert receipt.ok is ok
    assert smtp.calls.count("quit") == attempts
    if not ok:
        assert "app-password" not in (receipt.error or "")


def test_starttls_is_negotiated(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            calls.append(f"connect:{host}:{port}")

        def ehlo(self) -> None:
            calls.append("ehlo")

        def starttls(self, context: Any) -> None:
            calls.append("starttls")

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    _default_smtp(settings(smtp_security="starttls", smtp_port=587))
    assert calls == ["connect:127.0.0.1:587", "ehlo", "starttls", "ehlo"]


def test_settings_from_env() -> None:
    env = {
        "KARYA_EMAIL_IMAP_HOST": "imap.gmail.com",
        "KARYA_EMAIL_SMTP_HOST": "smtp.gmail.com",
        "KARYA_EMAIL_USERNAME": BUSINESS,
        "KARYA_EMAIL_PASSWORD": "pw",
        "KARYA_EMAIL_SMTP_PORT": "465",
        "KARYA_EMAIL_SMTP_SECURITY": "ssl",
    }
    loaded = EmailSettings.from_env(env, poll_seconds=30)
    assert loaded.from_address == BUSINESS
    assert loaded.smtp_port == 465 and loaded.smtp_security == "ssl"
    assert loaded.poll_seconds == 30
    assert "pw" not in repr(loaded)
    with pytest.raises(EmailConfigError, match="KARYA_EMAIL_PASSWORD"):
        EmailSettings.from_env({k: v for k, v in env.items() if k != "KARYA_EMAIL_PASSWORD"})
    with pytest.raises(EmailConfigError, match="environment"):
        EmailSettings.from_env(env, password="in-yaml")


# ------------------------------------------------------------ real SMTP (aiosmtpd)
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def smtp_server() -> Iterator[tuple[int, list[bytes]]]:
    controller_mod = pytest.importorskip("aiosmtpd.controller")
    received: list[bytes] = []

    class Handler:
        async def handle_DATA(self, server: Any, session: Any, envelope: Any) -> str:  # noqa: N802
            received.append(envelope.content)
            return "250 OK"

    port = _free_port()
    controller = controller_mod.Controller(Handler(), hostname="127.0.0.1", port=port)
    controller.start()
    try:
        yield port, received
    finally:
        controller.stop()


async def test_send_over_real_smtp_socket(smtp_server: tuple[int, list[bytes]]) -> None:
    port, received = smtp_server
    connector = ImapSmtpConnector(
        settings(smtp_port=port, smtp_username="", smtp_password="", password="")
    )
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="Namaste!", subject="Hello"))
    assert receipt.ok, receipt.error
    assert len(received) == 1
    delivered = email.message_from_bytes(received[0], policy=email.policy.default)
    assert delivered["Subject"] == "Hello"
    assert delivered["Message-ID"] == receipt.provider_message_id
    assert isinstance(delivered, EmailMessage)
    assert delivered.get_content().strip() == "Namaste!"


# ------------------------------------------------------------ sender authentication
GOOGLE = "mx.google.com"


def _auth(results: str, authserv: str = GOOGLE) -> str:
    return f"{authserv}; {results}"


@pytest.mark.parametrize(
    ("headers", "verified"),
    [
        ([], False),
        ([_auth("dmarc=pass (p=NONE) header.from=example.com")], True),
        ([_auth("dkim=pass header.i=@example.com header.s=s1; dmarc=fail")], True),
        ([_auth("dkim=pass header.d=mail.example.com")], True),
        ([_auth("dkim=pass header.d=evil.example; spf=pass; dmarc=fail")], False),
        ([_auth("spf=pass smtp.mailfrom=example.com")], False),
        ([_auth("dmarc=pass header.from=example.com", authserv="evil.example")], False),
        # The provider stamps its header on top; a forged one further down is ignored.
        (
            [
                _auth("dmarc=fail header.from=example.com"),
                _auth("dmarc=pass header.from=example.com"),
            ],
            False,
        ),
    ],
)
def test_sender_verification_from_authentication_results(
    headers: list[str], verified: bool
) -> None:
    prefix = "".join(f"Authentication-Results: {value}\r\n" for value in headers)
    raw = prefix.encode() + raw_mail(sender="Priya <priya@example.com>")
    parsed = parse_email(raw, trusted_authserv_ids=[GOOGLE])
    assert parsed.sender_verified is verified
    assert parse_email(raw).sender_verified is False  # nothing trusted, nothing verified


@pytest.mark.parametrize(
    ("options", "header", "verified"),
    [
        ({"trusted_authserv_ids": GOOGLE}, _auth("dmarc=pass header.from=example.com"), True),
        ({"trusted_authserv_ids": GOOGLE}, None, False),
        ({}, _auth("dmarc=pass header.from=example.com"), False),
        ({"require_authenticated_sender": False}, None, True),
    ],
)
async def test_events_carry_sender_verification(
    db: Database, options: dict[str, Any], header: str | None, verified: bool
) -> None:
    prefix = f"Authentication-Results: {header}\r\n".encode() if header else b""
    imap = FakeIMAP({b"1": prefix + raw_mail()})
    connector = ImapSmtpConnector(settings(**options), db=db, imap_factory=imap)
    sink = Sink()
    await connector.start(sink)
    await connector.poll_once()
    assert sink.events[0].sender_verified is verified


def test_trusted_authserv_ids_from_env() -> None:
    env = {
        "KARYA_EMAIL_IMAP_HOST": "imap.example",
        "KARYA_EMAIL_SMTP_HOST": "smtp.example",
        "KARYA_EMAIL_USERNAME": BUSINESS,
        "KARYA_EMAIL_PASSWORD": "pw",
        "KARYA_EMAIL_TRUSTED_AUTHSERV_IDS": "mx.google.com, mx.zoho.in",
    }
    loaded = EmailSettings.from_env(env)
    assert loaded.trusted_authserv_ids == ["mx.google.com", "mx.zoho.in"]
    assert loaded.require_authenticated_sender is True
