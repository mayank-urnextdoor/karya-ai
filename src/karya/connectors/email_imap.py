"""Email connector: IMAP polling for inbound, SMTP for outbound (standard library only).

Inbound
    Every ``poll_seconds`` the connector opens an IMAP session (TLS by default), selects
    the mailbox, searches ``UNSEEN UNKEYWORD $KaryaFailed`` and fetches each message
    with ``BODY.PEEK[]`` so it is *not* marked seen until the engine has handled it.
    Each message becomes an :class:`~karya.events.Event` with plain text only: the
    ``text/plain`` part (or tag-stripped HTML), with quoted replies and signatures
    removed. Auto-replies, bounces and mailing-list traffic are marked seen and skipped so
    the agent never talks to another robot. Message-ID based de-duplication guards
    against reprocessing. Headers are parsed defensively (a hostile header falls back to
    its raw value), and a message that still cannot be processed is flagged
    ``$KaryaFailed`` (or marked seen if the server has no custom keywords) and audited, so
    it can never block the inbox.

Threading
    ``Event.thread_id`` is ``email:<root Message-ID>`` where the root is the first id in
    ``References`` (else ``In-Reply-To``, else the message's own id), so a customer's
    replies land in the same karya thread. The thread belongs to the address that started
    it: mail from any other sender on the same root gets its own thread,
    ``email:<root Message-ID>#<sender>``. For each thread the connector remembers the
    latest Message-ID, the References chain and the subject; replies sent on that thread
    carry ``In-Reply-To``/``References`` and ``Re: <subject>`` so mail clients thread them.

Sender authentication
    ``From:`` is trivially forged. With ``require_authenticated_sender`` (default) a mail
    counts as verified only if the first ``Authentication-Results`` header stamped by one
    of ``trusted_authserv_ids`` (your provider, e.g. ``mx.google.com``) reports
    ``dmarc=pass`` or an aligned ``dkim=pass``. Unverified mail becomes an event with
    ``sender_verified=False``; the tool gate then sends every non-read tool call to the
    owner for approval.

Outbound
    SMTP with STARTTLS (port 587, default), implicit TLS (465) or plain (tests only).
    Transient failures (connection drops, 4xx replies) are retried with backoff; 5xx
    replies are returned as ``SendReceipt(ok=False)``.

Blocking ``imaplib``/``smtplib`` calls run in worker threads (``asyncio.to_thread``).
"""

from __future__ import annotations

import asyncio
import contextlib
import email
import email.policy
import hashlib
import html
import imaplib
import logging
import os
import re
import smtplib
import ssl
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.utils import formataddr, getaddresses, make_msgid, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator

from karya.clock import Clock, SystemClock
from karya.connectors.base import EventSink, OutboundMessage, SendReceipt
from karya.events import Attachment, Contact, Event

if TYPE_CHECKING:
    from fastapi import APIRouter

    from karya.storage import Database

__all__ = [
    "EmailConfigError",
    "EmailSettings",
    "ImapSmtpConnector",
    "ParsedEmail",
    "extract_text",
    "parse_email",
    "strip_quoted",
]

log = logging.getLogger("karya.connectors.email")

FAILED_KEYWORD = "$KaryaFailed"
"""IMAP keyword set on mail that could not be processed (kept unread, never re-fetched)."""

_SECRET_OPTIONS = frozenset({"password", "smtp_password", "username", "smtp_username"})


class EmailConfigError(ValueError):
    pass


class EmailSettings(BaseModel):
    imap_host: str
    imap_port: int = 993
    imap_security: Literal["ssl", "starttls", "none"] = "ssl"
    username: str
    password: SecretStr
    mailbox: str = "INBOX"
    smtp_host: str
    smtp_port: int = 587
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    from_address: str
    from_name: str | None = None
    default_subject: str = "Message from us"
    poll_seconds: float = 60.0
    max_per_poll: int = 25
    timeout: float = 30.0
    max_retries: int = 3
    backoff_base: float = 1.0
    require_authenticated_sender: bool = True
    trusted_authserv_ids: list[str] = Field(default_factory=list)

    @field_validator("trusted_authserv_ids", mode="before")
    @classmethod
    def _one_or_many(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return value

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **options: Any) -> EmailSettings:
        """Read ``KARYA_EMAIL_*`` variables; non-secret ``options`` come from ``karya.yaml``.

        Required: ``KARYA_EMAIL_IMAP_HOST``, ``KARYA_EMAIL_SMTP_HOST``,
        ``KARYA_EMAIL_USERNAME``, ``KARYA_EMAIL_PASSWORD``. ``KARYA_EMAIL_FROM`` defaults to
        the username. Optional: ``_IMAP_PORT``, ``_IMAP_SECURITY``, ``_SMTP_PORT``,
        ``_SMTP_SECURITY``, ``_SMTP_USERNAME``, ``_SMTP_PASSWORD``, ``_FROM_NAME``,
        ``_MAILBOX``, ``_POLL_SECONDS``, ``_TRUSTED_AUTHSERV_IDS`` (comma-separated).
        """
        secrets_in_yaml = _SECRET_OPTIONS & set(options)
        if secrets_in_yaml:
            raise EmailConfigError(
                f"put {sorted(secrets_in_yaml)} in the environment, not in karya.yaml"
            )
        env = os.environ if env is None else env
        values: dict[str, Any] = dict(options)
        mapping = {
            "imap_host": "IMAP_HOST",
            "imap_port": "IMAP_PORT",
            "imap_security": "IMAP_SECURITY",
            "smtp_host": "SMTP_HOST",
            "smtp_port": "SMTP_PORT",
            "smtp_security": "SMTP_SECURITY",
            "username": "USERNAME",
            "password": "PASSWORD",
            "smtp_username": "SMTP_USERNAME",
            "smtp_password": "SMTP_PASSWORD",
            "from_address": "FROM",
            "from_name": "FROM_NAME",
            "mailbox": "MAILBOX",
            "poll_seconds": "POLL_SECONDS",
            "trusted_authserv_ids": "TRUSTED_AUTHSERV_IDS",
        }
        for field, suffix in mapping.items():
            value = env.get(f"KARYA_EMAIL_{suffix}")
            if value:
                values[field] = value
        values.setdefault("from_address", values.get("username"))
        required = {
            "imap_host": "IMAP_HOST",
            "smtp_host": "SMTP_HOST",
            "username": "USERNAME",
            "password": "PASSWORD",
        }
        missing = [f"KARYA_EMAIL_{v}" for k, v in required.items() if not values.get(k)]
        if missing:
            raise EmailConfigError(f"missing environment variables: {', '.join(missing)}")
        return cls.model_validate(values)


# ------------------------------------------------------------------------ parsing
class _TextExtractor(HTMLParser):
    _BLOCK = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._quote = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = " ".join(v or "" for k, v in attrs if k == "class")
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag == "blockquote" or "gmail_quote" in classes:
            self._quote += 1
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1
        elif tag in {"blockquote"} and self._quote:
            self._quote -= 1
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip and not self._quote:
            self.parts.append(data)


def _html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    text = html.unescape("".join(parser.parts))
    return re.sub(r"\n{3,}", "\n\n", text)


_ATTRIBUTION = re.compile(
    r"^\s*(on\s.{0,200}?\bwrote:|.{0,200}\b(wrote|schrieb|a écrit|escribió|ने लिखा):)\s*$",
    re.IGNORECASE,
)
_ATTRIBUTION_START = re.compile(r"^\s*on\s.+", re.IGNORECASE)
_SEPARATORS = re.compile(
    r"^\s*(-{2,}\s*original message\s*-{2,}|_{10,}|-{5,}\s*forwarded message\s*-{5,})\s*$",
    re.IGNORECASE,
)
_OUTLOOK_HEADER = re.compile(r"^\s*(from|sent|to|subject|date):\s", re.IGNORECASE)
_MOBILE_SIG = re.compile(r"^\s*sent from my \w+", re.IGNORECASE)


def strip_quoted(text: str) -> str:
    """Keep only the new part of a reply: drop quotes, attributions and signatures."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    for i, line in enumerate(lines):
        if line.rstrip() == "--" or line == "-- ":  # RFC 3676 signature delimiter
            break
        if _SEPARATORS.match(line) or _MOBILE_SIG.match(line) or _ATTRIBUTION.match(line):
            break
        # Gmail wraps long attributions: "On Mon, 7 Dec 2026 at 10:00, Name <a@b.c>\nwrote:"
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if _ATTRIBUTION_START.match(line) and _ATTRIBUTION.match(f"{line} {nxt}"):
            break
        # Outlook: a "From:" line followed by more header lines starts the quoted mail.
        if line.lower().lstrip().startswith("from:") and _OUTLOOK_HEADER.match(nxt or "") and kept:
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _decode_part(part: Message) -> str:
    getter = getattr(part, "get_content", None)
    if getter is not None:
        try:
            return str(getter())
        except (LookupError, ValueError):
            pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    return str(payload or "")


def extract_text(msg: Message) -> str:
    """Plain text of an email: ``text/plain`` preferred, else HTML converted to text."""
    if isinstance(msg, EmailMessage):
        body = msg.get_body(preferencelist=("plain", "html"))
        if body is None:
            return ""
        content = _decode_part(body)
        return _html_to_text(content) if body.get_content_subtype() == "html" else content
    for part in msg.walk():
        if part.get_content_type() == "text/plain" and not part.get_filename():
            return _decode_part(part)
    return ""


def _attachments(msg: Message) -> list[Attachment]:
    found: list[Attachment] = []
    for part in msg.walk():
        filename = part.get_filename()
        if not filename or part.is_multipart():
            continue
        mime = part.get_content_type()
        major = mime.split("/")[0]
        kind = major if major in {"image", "audio", "video"} else "document"
        # Content is not stored: the event carries a reference only.
        found.append(Attachment(kind=kind, mime_type=mime, filename=filename))
    return found


_MSGID = re.compile(r"<[^<>\s]+>")


def _ids(value: str | None) -> list[str]:
    return _MSGID.findall(value or "")


class ParsedEmail(BaseModel):
    message_id: str
    sender: str
    sender_name: str | None
    subject: str
    text: str
    attachments: list[Attachment] = Field(default_factory=list)
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    date: datetime | None = None
    automated: bool = False
    sender_verified: bool = False

    @property
    def root_id(self) -> str:
        if self.references:
            return self.references[0]
        return self.in_reply_to or self.message_id


_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_ANGLE_ADDR = re.compile(r"<([^<>\s]+@[^<>\s]+)>\s*$")


def _one_line(value: str) -> str:
    """Collapse CR/LF and other control characters (header values are single-line)."""
    return _CONTROL.sub(" ", value).strip()


def _decode_words(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # malformed encoded-words: keep the raw text
        return value


def _raw_header(msg: Message, name: str) -> str:
    for key, value in msg.raw_items():
        if key.lower() == name.lower():
            return str(value)
    return ""


def _header(msg: Message, name: str) -> str:
    """A header as one line of text; never raises.

    ``email.policy.default`` parses headers lazily and raises on hostile values (e.g. an
    encoded display name that decodes to CR/LF). One bad header must not make the whole
    message unprocessable, so fall back to decoding the raw value ourselves.
    """
    try:
        value = str(msg.get(name, "") or "")
    except Exception:
        value = _decode_words(_raw_header(msg, name))
    return _one_line(value)


def _sender(msg: Message) -> tuple[str, str]:
    """``(display name, address)`` of ``From:``, tolerant of malformed display names."""
    try:
        name, address = parseaddr(str(msg.get("From", "") or ""))
    except Exception:
        raw = _one_line(_raw_header(msg, "From"))
        angle = _ANGLE_ADDR.search(raw)
        if angle is None:
            name, address = parseaddr(raw)
        else:
            name, address = raw[: angle.start()].strip().strip('"'), angle.group(1)
        name = _decode_words(name)
    return _one_line(name), _one_line(address)


def _is_automated(msg: Message, sender: str) -> bool:
    auto = (_header(msg, "Auto-Submitted") or "no").lower()
    precedence = _header(msg, "Precedence").lower()
    local = sender.split("@")[0].lower()
    return (
        auto != "no"
        or precedence in {"bulk", "junk", "list", "auto_reply"}
        or "List-Id" in msg
        or "X-Autoreply" in msg
        or "X-Autorespond" in msg
        or local in {"mailer-daemon", "postmaster", "noreply", "no-reply", "donotreply"}
    )


_COMMENT = re.compile(r"\([^()]*\)")
_RESINFO = re.compile(r"^\s*([a-z0-9_-]+)\s*=\s*([a-z0-9_-]+)(.*)$", re.I | re.S)
_PROP = re.compile(r"\b(header\.(?:d|i|from))\s*=\s*@?([^\s;]+)", re.I)


def _aligned(domain: str, other: str) -> bool:
    """Relaxed alignment: one domain equals or is a subdomain of the other."""
    other = other.lower().rstrip(".")
    if "." not in other:
        return False
    return domain == other or domain.endswith(f".{other}") or other.endswith(f".{domain}")


def sender_authenticated(msg: Message, sender: str, trusted_authserv_ids: Iterable[str]) -> bool:
    """Whether the ``From`` domain passed DMARC (or aligned DKIM) per a trusted
    ``Authentication-Results`` header (RFC 8601).

    Anyone can write an ``Authentication-Results`` header into a mail, so only headers
    whose authserv-id is one of ``trusted_authserv_ids`` (the id your own mail provider
    stamps, e.g. ``mx.google.com``) count, and only the first such header: the provider
    adds its header on top, above anything the sender put in the message.
    """
    trusted = {t.strip().lower() for t in trusted_authserv_ids if t.strip()}
    domain = sender.rpartition("@")[2].lower()
    if not trusted or not domain:
        return False
    for key, value in msg.raw_items():
        if key.lower() != "authentication-results":
            continue
        text = _COMMENT.sub(" ", _one_line(str(value)))
        authserv, _, results = text.partition(";")
        words = authserv.split()
        if not words or words[0].lower() not in trusted:
            continue
        for resinfo in results.split(";"):
            match = _RESINFO.match(resinfo)
            if match is None or match.group(2).lower() != "pass":
                continue
            method = match.group(1).lower()
            props = {k.lower(): v for k, v in _PROP.findall(match.group(3))}
            if method == "dmarc" and _aligned(domain, props.get("header.from", domain)):
                return True
            signer = props.get("header.d") or props.get("header.i", "").rpartition("@")[2]
            if method == "dkim" and signer and _aligned(domain, signer):
                return True
        return False
    return False


def parse_email(raw: bytes, *, trusted_authserv_ids: Iterable[str] = ()) -> ParsedEmail:
    """Parse a raw message. ``sender_verified`` is set from ``Authentication-Results``
    headers stamped by one of ``trusted_authserv_ids`` (see :func:`sender_authenticated`).
    """
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, address = _sender(msg)
    message_ids = _ids(_header(msg, "Message-ID"))
    in_reply_to = _ids(_header(msg, "In-Reply-To"))
    date: datetime | None = None
    with contextlib.suppress(TypeError, ValueError, IndexError):
        date = parsedate_to_datetime(_header(msg, "Date"))
        if date is not None and date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
    fallback_id = f"<no-id-{hashlib.sha256(raw).hexdigest()[:24]}@karya.invalid>"
    return ParsedEmail(
        message_id=message_ids[0] if message_ids else fallback_id,
        sender=address.strip().lower(),
        sender_name=name or None,
        subject=_header(msg, "Subject"),
        text=strip_quoted(extract_text(msg)),
        attachments=_attachments(msg),
        in_reply_to=in_reply_to[0] if in_reply_to else None,
        references=_ids(_header(msg, "References")),
        date=date,
        automated=_is_automated(msg, address),
        sender_verified=sender_authenticated(msg, address, trusted_authserv_ids),
    )


# ----------------------------------------------------------------------- connector
ImapFactory = Callable[["EmailSettings"], imaplib.IMAP4]
SmtpFactory = Callable[["EmailSettings"], smtplib.SMTP]
Sleep = Callable[[float], Awaitable[None]]


def _default_imap(settings: EmailSettings) -> imaplib.IMAP4:
    if settings.imap_security == "ssl":
        return imaplib.IMAP4_SSL(
            settings.imap_host,
            settings.imap_port,
            ssl_context=ssl.create_default_context(),
            timeout=settings.timeout,
        )
    conn = imaplib.IMAP4(settings.imap_host, settings.imap_port, timeout=settings.timeout)
    if settings.imap_security == "starttls":
        conn.starttls(ssl_context=ssl.create_default_context())
    return conn


def _default_smtp(settings: EmailSettings) -> smtplib.SMTP:
    if settings.smtp_security == "ssl":
        return smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port,
            timeout=settings.timeout,
            context=ssl.create_default_context(),
        )
    conn = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=settings.timeout)
    if settings.smtp_security == "starttls":
        conn.ehlo()
        conn.starttls(context=ssl.create_default_context())
        conn.ehlo()
    return conn


class _ThreadState(BaseModel):
    subject: str = ""
    last_id: str | None = None
    references: list[str] = Field(default_factory=list)
    reply_to: str | None = None
    contact: str | None = None  # the address that started the thread; owns it


class ImapSmtpConnector:
    """Real email channel; drop-in replacement for :class:`FakeEmailConnector`."""

    name = "email"

    def __init__(
        self,
        settings: EmailSettings,
        *,
        db: Database | None = None,
        clock: Clock | None = None,
        imap_factory: ImapFactory = _default_imap,
        smtp_factory: SmtpFactory = _default_smtp,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock or SystemClock()
        self._imap_factory = imap_factory
        self._smtp_factory = smtp_factory
        self._sleep = sleep
        self._sink: EventSink | None = None
        self._task: asyncio.Task[None] | None = None
        self._kv = db.kv("connector.email") if db is not None else None
        self._threads: dict[str, _ThreadState] = {}
        self._seen_ids: set[str] = set()
        if settings.require_authenticated_sender and not settings.trusted_authserv_ids:
            log.warning(
                "email: no trusted_authserv_ids configured, so no sender can be verified; "
                "write actions from email will all need the owner's approval"
            )

    # lifecycle -----------------------------------------------------------------
    async def start(self, sink: EventSink) -> None:
        self._sink = sink
        if self.settings.poll_seconds > 0 and self._task is None:
            self._task = asyncio.create_task(self._poll_forever())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def webhook_router(self) -> APIRouter | None:
        return None

    async def _poll_forever(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep polling after transient IMAP failures
                log.warning("IMAP poll failed: %s", type(exc).__name__)
            await self._sleep(self.settings.poll_seconds)

    # inbound -------------------------------------------------------------------
    async def poll_once(self) -> int:
        """Fetch UNSEEN mail, dispatch events, then mark handled mail seen."""
        fetched = await asyncio.to_thread(self._fetch_unseen)
        handled: list[bytes] = []
        failed: list[bytes] = []
        dispatched = 0
        for uid, raw in fetched:
            try:
                parsed = parse_email(raw, trusted_authserv_ids=self.settings.trusted_authserv_ids)
                if await self._dispatch(parsed):
                    dispatched += 1
            except Exception as exc:
                # Never leave a message that cannot be processed in the UNSEEN set: the
                # search would return it first on every poll and starve the inbox.
                log.exception("could not process email uid=%s; flagging it", uid)
                failed.append(uid)
                if self.db is not None:
                    self.db.audit.record(
                        "system",
                        "email.unprocessable",
                        subject=f"imap_uid:{uid.decode(errors='replace')}",
                        error=type(exc).__name__,
                    )
                continue
            handled.append(uid)
        if handled or failed:
            await asyncio.to_thread(self._store_flags, handled, failed)
        return dispatched

    def _fetch_unseen(self) -> list[tuple[bytes, bytes]]:
        conn = self._imap_factory(self.settings)
        try:
            conn.login(self.settings.username, self.settings.password.get_secret_value())
            conn.select(self.settings.mailbox)
            status, data = conn.uid("SEARCH", "UNSEEN", "UNKEYWORD", FAILED_KEYWORD)
            if status != "OK" or not data or not data[0]:
                return []
            uids = data[0].split()[: self.settings.max_per_poll]
            found: list[tuple[bytes, bytes]] = []
            for uid in uids:
                status, parts = conn.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
                if status != "OK":
                    continue
                for part in parts:
                    if isinstance(part, tuple) and len(part) >= 2:
                        found.append((uid, bytes(part[1])))
                        break
            return found
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    def _store_flags(self, seen: list[bytes], failed: list[bytes]) -> None:
        """Mark handled mail ``\\Seen``; flag failed mail ``$KaryaFailed``.

        Failed mail stays unread so the owner notices it in their mail client, but the
        keyword keeps it out of the next search. Servers that refuse custom keywords get
        ``\\Seen`` instead (the failure is in the audit log either way).
        """
        conn = self._imap_factory(self.settings)
        try:
            conn.login(self.settings.username, self.settings.password.get_secret_value())
            conn.select(self.settings.mailbox)
            if seen:
                conn.uid("STORE", b",".join(seen).decode(), "+FLAGS", "(\\Seen)")
            if failed:
                uids = b",".join(failed).decode()
                try:
                    status, _ = conn.uid("STORE", uids, "+FLAGS", f"({FAILED_KEYWORD})")
                except imaplib.IMAP4.error:
                    status = "NO"
                if status != "OK":
                    conn.uid("STORE", uids, "+FLAGS", "(\\Seen)")
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    def _seen_before(self, message_id: str) -> bool:
        if message_id in self._seen_ids:
            return True
        if self._kv is not None:
            if self._kv.get(f"seen:{message_id}") is not None:
                return True
            self._kv.set(f"seen:{message_id}", self.clock.now().isoformat())
        self._seen_ids.add(message_id)
        return False

    async def _dispatch(self, parsed: ParsedEmail) -> bool:
        own = self.settings.from_address.lower()
        if parsed.automated or not parsed.sender or parsed.sender == own:
            log.info("skipping automated/own email %s", parsed.message_id)
            return False
        if self._seen_before(parsed.message_id):
            return False
        thread_id = self._thread_id_for(parsed)
        state = self._thread(thread_id)
        state.contact = state.contact or parsed.sender
        state.subject = state.subject or parsed.subject
        state.last_id = parsed.message_id
        refs = parsed.references or ([parsed.in_reply_to] if parsed.in_reply_to else [])
        state.references = _dedupe([*state.references, *refs, parsed.message_id])[-20:]
        state.reply_to = parsed.sender
        self._save_thread(thread_id, state)
        if self._sink is None:
            log.error("email %s dropped: connector not started", parsed.message_id)
            return False
        text = parsed.text
        if parsed.subject and not text:
            text = parsed.subject
        event = Event(
            channel=self.name,
            contact=Contact(email=parsed.sender, name=parsed.sender_name),
            text=text,
            attachments=parsed.attachments,
            raw={
                "provider": "imap",
                "message_id": parsed.message_id,
                "subject": parsed.subject,
                "in_reply_to": parsed.in_reply_to,
                "references": parsed.references,
            },
            received_at=parsed.date or self.clock.now(),
            thread_id=thread_id,
            sender_verified=parsed.sender_verified
            or not self.settings.require_authenticated_sender,
        )
        try:
            await self._sink(event)
        except Exception:
            log.exception("engine failed to handle email event %s", event.id)
        return True

    def _thread_id_for(self, parsed: ParsedEmail) -> str:
        """The karya thread for an inbound mail.

        ``References``/``In-Reply-To`` are chosen by the sender, so they cannot decide on
        their own whose conversation a mail joins: an existing thread is reused only when
        the sender is the address that owns it. Anyone else replying on (or forging) the
        same root gets a separate thread keyed by their own address, and so never sees the
        owner's history or takes over the owner's replies.
        """
        base = f"email:{parsed.root_id}"
        state = self._thread(base)
        owner = state.contact or state.reply_to
        if owner is None or owner == parsed.sender:
            return base
        return f"{base}#{parsed.sender}"

    def _thread(self, thread_id: str) -> _ThreadState:
        if thread_id in self._threads:
            return self._threads[thread_id]
        state = _ThreadState()
        if self._kv is not None:
            stored = self._kv.get(f"thread:{thread_id}")
            if isinstance(stored, dict):
                state = _ThreadState.model_validate(stored)
        self._threads[thread_id] = state
        return state

    def _save_thread(self, thread_id: str, state: _ThreadState) -> None:
        self._threads[thread_id] = state
        if self._kv is not None:
            self._kv.set(f"thread:{thread_id}", state.model_dump())

    # outbound ------------------------------------------------------------------
    def build_message(self, contact: Contact, message: OutboundMessage) -> EmailMessage:
        if not contact.email:
            raise LookupError("contact has no email address")
        state = self._thread(message.thread_id) if message.thread_id else _ThreadState()
        subject = message.subject or (
            _re(state.subject) if state.subject else self.settings.default_subject
        )
        domain = self.settings.from_address.rpartition("@")[2] or None
        msg = EmailMessage()
        msg["From"] = formataddr((self.settings.from_name or "", self.settings.from_address))
        msg["To"] = formataddr((contact.name or "", contact.email))
        msg["Subject"] = subject.replace("\r", " ").replace("\n", " ")
        msg["Date"] = email.utils.format_datetime(self.clock.now())
        msg["Message-ID"] = make_msgid(domain=domain)
        msg["Auto-Submitted"] = "auto-replied" if state.last_id else "auto-generated"
        if state.last_id:
            msg["In-Reply-To"] = state.last_id
            msg["References"] = " ".join(_dedupe([*state.references, state.last_id]))
        msg.set_content(message.text)
        return msg

    async def send(self, contact: Contact, message: OutboundMessage) -> SendReceipt:
        try:
            msg = self.build_message(contact, message)
        except LookupError as exc:
            return SendReceipt(ok=False, channel=self.name, error=str(exc))
        recipients = [addr for _, addr in getaddresses([str(msg["To"])]) if addr]
        error = "unknown error"
        for attempt in range(self.settings.max_retries + 1):
            try:
                await asyncio.to_thread(self._smtp_send, msg, recipients)
            except smtplib.SMTPResponseException as exc:
                error = f"smtp {exc.smtp_code}: {_short(exc.smtp_error)}"
                retryable = 400 <= exc.smtp_code < 500
            except smtplib.SMTPRecipientsRefused as exc:
                codes = [code for code, _ in exc.recipients.values()]
                error = f"smtp recipients refused: {codes}"
                retryable = all(400 <= c < 500 for c in codes)
            except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError) as exc:
                error = f"smtp connection error: {type(exc).__name__}"
                retryable = True
            except smtplib.SMTPException as exc:
                error = f"smtp error: {type(exc).__name__}"
                retryable = False
            else:
                message_id = str(msg["Message-ID"])
                if message.thread_id:
                    state = self._thread(message.thread_id)
                    state.subject = state.subject or str(msg["Subject"])
                    state.references = _dedupe([*state.references, message_id])[-20:]
                    state.last_id = message_id
                    self._save_thread(message.thread_id, state)
                return SendReceipt(ok=True, channel=self.name, provider_message_id=message_id)
            if not retryable or attempt == self.settings.max_retries:
                break
            await self._sleep(self.settings.backoff_base * (2**attempt))
        log.warning("email send failed: %s", error)
        return SendReceipt(ok=False, channel=self.name, error=error)

    def _smtp_send(self, msg: EmailMessage, recipients: list[str]) -> None:
        conn = self._smtp_factory(self.settings)
        try:
            username = self.settings.smtp_username or self.settings.username
            secret = self.settings.smtp_password or self.settings.password
            if username and secret.get_secret_value():
                conn.login(username, secret.get_secret_value())
            conn.send_message(msg, from_addr=self.settings.from_address, to_addrs=recipients)
        finally:
            with contextlib.suppress(Exception):
                conn.quit()


def _re(subject: str) -> str:
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if i))


def _short(value: bytes | str) -> str:
    text = value.decode(errors="replace") if isinstance(value, bytes) else str(value)
    return text[:200]
