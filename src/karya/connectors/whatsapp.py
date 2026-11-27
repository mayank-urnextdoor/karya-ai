"""WhatsApp Cloud API connector (Meta Graph API).

Inbound
    ``GET  /webhooks/whatsapp``  - Meta's subscription handshake (``hub.mode``,
    ``hub.verify_token``, ``hub.challenge``).
    ``POST /webhooks/whatsapp``  - message and status notifications. The raw body must
    carry a valid ``X-Hub-Signature-256`` (HMAC-SHA256 with the app secret); unsigned or
    mis-signed requests are rejected with 401 before the JSON is even parsed.

    Messages become :class:`~karya.events.Event` objects (text, button/list replies,
    template quick-reply buttons, media as ``whatsapp-media:<id>`` references, locations).
    Each ``wamid`` is processed once: Meta redelivers webhooks it thinks failed, so ids
    are remembered (in the database KV store when one is given, else in memory).
    Delivery statuses (sent/delivered/read/failed) are written to the audit log.

Outbound
    Free-form text is only allowed inside the 24-hour customer-service window, measured
    from the contact's last inbound WhatsApp message in storage. Outside the window the
    connector sends an approved *template* instead (configured per message type, with a
    ``default``); if none is configured the send fails with ``outside_24h_window`` rather
    than letting Meta reject it. 429/5xx and Meta throttling codes are retried with
    exponential backoff; other 4xx are not.

The connector enforces only *provider* rules (window, templates). Business rules
(opt-out, quiet hours, rate limits) stay in :class:`karya.outbound.OutboundGateway`.
Access tokens and the app secret are held as :class:`pydantic.SecretStr` and are never
logged or included in receipts.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, SecretStr

from karya.clock import Clock, SystemClock, ensure_aware
from karya.connectors.base import EventSink, OutboundMessage, SendReceipt
from karya.events import Attachment, Contact, Event
from karya.security import constant_time_equals

if TYPE_CHECKING:
    from karya.storage import Database

__all__ = [
    "SERVICE_WINDOW",
    "TemplateSpec",
    "WhatsAppCloudConnector",
    "WhatsAppConfigError",
    "WhatsAppSettings",
    "parse_webhook",
    "verify_signature",
]

log = logging.getLogger("karya.connectors.whatsapp")

SERVICE_WINDOW = timedelta(hours=24)
"""Meta's customer-service window: free-form messages only within 24h of the last inbound."""

DEFAULT_API_VERSION = "v26.0"
MAX_TEXT_CHARS = 4096
# Graph error codes that mean "slow down" even when the HTTP status is 400.
_THROTTLE_CODES = frozenset({4, 80007, 130429, 131056})
_MEDIA_TYPES = frozenset({"image", "audio", "video", "document", "sticker"})
_SECRET_OPTIONS = frozenset({"access_token", "app_secret", "verify_token"})


class WhatsAppConfigError(ValueError):
    pass


class TemplateSpec(BaseModel):
    """An approved message template.

    ``body_params`` lists, in order, where each ``{{n}}`` body variable comes from:
    ``"{text}"`` is the outbound text, ``"{name}"`` the contact's name, anything else is
    looked up in ``OutboundMessage.metadata`` (missing keys become an empty string).
    """

    name: str
    language: str = "en"
    body_params: list[str] = Field(default_factory=list)


class WhatsAppSettings(BaseModel):
    phone_number_id: str
    access_token: SecretStr
    app_secret: SecretStr
    verify_token: SecretStr
    api_version: str = DEFAULT_API_VERSION
    base_url: str = "https://graph.facebook.com"
    templates: dict[str, TemplateSpec] = Field(default_factory=dict)
    """Templates by message type; ``default`` is used for sends outside the window."""
    window_margin: timedelta = timedelta(minutes=5)
    """Treat the window as closing this much early, to absorb clock skew and latency."""
    max_retries: int = 3
    backoff_base: float = 0.5
    backoff_max: float = 30.0
    timeout: float = 15.0
    max_concurrent_events: int = Field(default=8, ge=1)
    """Webhook events handled at once; the rest wait their turn (bounds model spend and
    memory under a burst)."""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **options: Any) -> WhatsAppSettings:
        """Secrets come from the environment; non-secret ``options`` from ``karya.yaml``.

        ``WHATSAPP_PHONE_NUMBER_ID``, ``WHATSAPP_ACCESS_TOKEN``, ``WHATSAPP_APP_SECRET``,
        ``WHATSAPP_VERIFY_TOKEN`` are required; ``WHATSAPP_API_VERSION`` is optional.
        """
        secrets_in_yaml = _SECRET_OPTIONS & set(options)
        if secrets_in_yaml:
            raise WhatsAppConfigError(
                f"put {sorted(secrets_in_yaml)} in the environment, not in karya.yaml"
            )
        env = os.environ if env is None else env
        names = {
            "phone_number_id": "WHATSAPP_PHONE_NUMBER_ID",
            "access_token": "WHATSAPP_ACCESS_TOKEN",
            "app_secret": "WHATSAPP_APP_SECRET",
            "verify_token": "WHATSAPP_VERIFY_TOKEN",
        }
        values: dict[str, Any] = dict(options)
        missing = []
        for field, var in names.items():
            if env.get(var):
                values[field] = env[var]
            elif field not in values:
                missing.append(var)
        if missing:
            raise WhatsAppConfigError(f"missing environment variables: {', '.join(missing)}")
        if env.get("WHATSAPP_API_VERSION"):
            values["api_version"] = env["WHATSAPP_API_VERSION"]
        return cls.model_validate(values)


# ------------------------------------------------------------------------ inbound
def verify_signature(body: bytes, header: str | None, app_secret: str) -> bool:
    """Check ``X-Hub-Signature-256: sha256=<hex>`` against the raw request body."""
    if not header or not header.startswith("sha256=") or not app_secret:
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return constant_time_equals(header.removeprefix("sha256=").strip().lower(), expected)


class InboundMessage(BaseModel):
    message_id: str
    contact: Contact
    text: str
    attachments: list[Attachment] = Field(default_factory=list)
    timestamp: datetime
    raw: dict[str, Any]


class StatusUpdate(BaseModel):
    message_id: str
    status: str
    recipient: str | None
    timestamp: datetime | None
    errors: list[dict[str, Any]] = Field(default_factory=list)


class ParsedWebhook(BaseModel):
    messages: list[InboundMessage] = Field(default_factory=list)
    statuses: list[StatusUpdate] = Field(default_factory=list)
    skipped: list[dict[str, Any]] = Field(default_factory=list)


def _ts(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value), tz=UTC)
    except (TypeError, ValueError):
        return None


def _message_content(msg: dict[str, Any]) -> tuple[str, list[Attachment], dict[str, Any]] | None:
    """Return (text, attachments, extra raw fields) or ``None`` for unsupported types."""
    kind = msg.get("type")
    extra: dict[str, Any] = {}
    if kind == "text":
        return str(msg.get("text", {}).get("body", "")), [], extra
    if kind == "interactive":
        inter = msg.get("interactive", {})
        reply = inter.get("button_reply") or inter.get("list_reply") or {}
        extra["reply_id"] = reply.get("id")
        extra["interactive_type"] = inter.get("type")
        return str(reply.get("title", "")), [], extra
    if kind == "button":  # quick-reply button on a template
        button = msg.get("button", {})
        extra["button_payload"] = button.get("payload")
        return str(button.get("text", "")), [], extra
    if kind in _MEDIA_TYPES:
        media = msg.get(kind, {})
        caption = media.get("caption")
        attachment = Attachment(
            kind="image" if kind == "sticker" else str(kind),
            url=f"whatsapp-media:{media.get('id')}",
            mime_type=media.get("mime_type"),
            filename=media.get("filename"),
            caption=caption,
        )
        extra["media_id"] = media.get("id")
        return str(caption or ""), [attachment], extra
    if kind == "location":
        loc = msg.get("location", {})
        label = ", ".join(str(loc[k]) for k in ("name", "address") if loc.get(k))
        url = None
        if "latitude" in loc and "longitude" in loc:
            url = f"geo:{loc['latitude']},{loc['longitude']}"
        return label, [Attachment(kind="location", url=url, caption=label or None)], extra
    return None


def parse_webhook(payload: dict[str, Any], *, phone_number_id: str | None = None) -> ParsedWebhook:
    """Flatten a Cloud API webhook into messages and statuses.

    Changes addressed to a different ``phone_number_id`` (one app, several numbers) are
    ignored. Messages from senders without a phone number (username-only users that
    WhatsApp identifies by a business-scoped user id) are skipped because karya keys
    contacts by E.164 phone.
    """
    parsed = ParsedWebhook()
    if payload.get("object") != "whatsapp_business_account":
        return parsed
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            if change.get("field") != "messages":
                continue
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            if phone_number_id and metadata.get("phone_number_id") not in (None, phone_number_id):
                continue
            names = {
                c.get("wa_id"): (c.get("profile") or {}).get("name")
                for c in value.get("contacts") or []
            }
            for msg in value.get("messages") or []:
                sender = msg.get("from")
                message_id = msg.get("id")
                content = _message_content(msg)
                if not sender or not message_id or content is None:
                    parsed.skipped.append(
                        {"id": message_id, "type": msg.get("type"), "has_phone": bool(sender)}
                    )
                    continue
                text, attachments, extra = content
                raw: dict[str, Any] = {
                    "provider": "whatsapp_cloud",
                    "message_id": message_id,
                    "type": msg.get("type"),
                    **{k: v for k, v in extra.items() if v is not None},
                }
                context = msg.get("context") or {}
                if context.get("id"):
                    raw["reply_to"] = context["id"]
                parsed.messages.append(
                    InboundMessage(
                        message_id=str(message_id),
                        contact=Contact(
                            phone=f"+{str(sender).lstrip('+')}", name=names.get(sender)
                        ),
                        text=text,
                        attachments=attachments,
                        timestamp=_ts(msg.get("timestamp")) or datetime.now(UTC),
                        raw=raw,
                    )
                )
            for status in value.get("statuses") or []:
                if not status.get("id"):
                    continue
                parsed.statuses.append(
                    StatusUpdate(
                        message_id=str(status["id"]),
                        status=str(status.get("status", "unknown")),
                        recipient=status.get("recipient_id"),
                        timestamp=_ts(status.get("timestamp")),
                        errors=list(status.get("errors") or []),
                    )
                )
    return parsed


# ----------------------------------------------------------------------- connector
LastInbound = Callable[[Contact], datetime | None]
Sleep = Callable[[float], Awaitable[None]]


class WhatsAppCloudConnector:
    """Real WhatsApp channel; drop-in replacement for :class:`FakeWhatsAppConnector`."""

    name = "whatsapp"

    def __init__(
        self,
        settings: WhatsAppSettings,
        *,
        db: Database | None = None,
        clock: Clock | None = None,
        client: httpx.AsyncClient | None = None,
        last_inbound: LastInbound | None = None,
        sleep: Sleep = asyncio.sleep,
        dedupe_capacity: int = 10_000,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock or SystemClock()
        self._client = client
        self._owns_client = client is None
        self._last_inbound_hook = last_inbound
        self._sleep = sleep
        self._sink: EventSink | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._dedupe_capacity = dedupe_capacity
        self._inbound_at: dict[str, datetime] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._slots = asyncio.Semaphore(settings.max_concurrent_events)
        self._kv = db.kv("connector.whatsapp") if db is not None else None

    # lifecycle -----------------------------------------------------------------
    async def start(self, sink: EventSink) -> None:
        self._sink = sink
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.settings.timeout)

    async def stop(self) -> None:
        await self.drain()
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def drain(self) -> None:
        """Wait for webhook events that are still being processed."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # inbound -------------------------------------------------------------------
    def webhook_router(self) -> APIRouter:
        router = APIRouter()

        @router.get("", response_class=PlainTextResponse)
        async def verify(request: Request) -> str:
            params = request.query_params
            token = params.get("hub.verify_token", "")
            expected = self.settings.verify_token.get_secret_value()
            if params.get("hub.mode") == "subscribe" and hmac.compare_digest(
                token.encode(), expected.encode()
            ):
                return params.get("hub.challenge", "")
            raise HTTPException(403, "verification failed")

        @router.post("")
        async def receive(request: Request) -> dict[str, Any]:
            body = await request.body()
            signature = request.headers.get("x-hub-signature-256")
            if not verify_signature(body, signature, self.settings.app_secret.get_secret_value()):
                log.warning("rejected WhatsApp webhook with missing or invalid signature")
                raise HTTPException(401, "invalid signature")
            try:
                payload = json.loads(body)
            except ValueError as exc:
                raise HTTPException(400, "invalid JSON") from exc
            if not isinstance(payload, dict):
                raise HTTPException(400, "invalid payload")
            accepted = await self.handle_payload(payload, background=True)
            return {"ok": True, "accepted": accepted}

        return router

    async def handle_payload(self, payload: dict[str, Any], *, background: bool = False) -> int:
        """Process a verified webhook payload; returns the number of new messages.

        With ``background=True`` events are dispatched as tasks so the webhook can answer
        Meta quickly (it retries slow responses); :meth:`drain` waits for them.
        """
        parsed = parse_webhook(payload, phone_number_id=self.settings.phone_number_id)
        for status in parsed.statuses:
            self._record_status(status)
        for skipped in parsed.skipped:
            self._audit("whatsapp.skipped", subject=f"wamid:{skipped.get('id')}", **skipped)
        accepted = 0
        for message in parsed.messages:
            if self._already_seen(message.message_id):
                continue
            accepted += 1
            key = message.contact.key
            previous = self._inbound_at.get(key)
            if previous is None or message.timestamp > previous:
                self._inbound_at[key] = message.timestamp
            event = Event(
                channel=self.name,
                contact=message.contact,
                text=message.text,
                attachments=message.attachments,
                raw=message.raw,
                received_at=message.timestamp,
            )
            if background:
                task = asyncio.create_task(self._dispatch_bounded(event))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                await self._dispatch(event)
        return accepted

    async def _dispatch_bounded(self, event: Event) -> None:
        async with self._slots:
            await self._dispatch(event)

    async def _dispatch(self, event: Event) -> None:
        if self._sink is None:
            log.error("WhatsApp event %s dropped: connector not started", event.id)
            return
        try:
            await self._sink(event)
        except Exception:
            log.exception("engine failed to handle WhatsApp event %s", event.id)

    def _already_seen(self, message_id: str) -> bool:
        if message_id in self._seen:
            return True
        if self._kv is not None:
            key = f"seen:{message_id}"
            if self._kv.get(key) is not None:
                return True
            self._kv.set(key, self.clock.now().isoformat())
        self._seen[message_id] = None
        if len(self._seen) > self._dedupe_capacity:
            self._seen.popitem(last=False)
        return False

    def _record_status(self, status: StatusUpdate) -> None:
        recipient = status.recipient or ""
        details: dict[str, Any] = {
            "status": status.status,
            "recipient": f"..{recipient[-4:]}" if recipient else None,
            "at": status.timestamp.isoformat() if status.timestamp else None,
        }
        if status.errors:
            details["errors"] = [
                {"code": e.get("code"), "title": e.get("title") or e.get("message")}
                for e in status.errors
            ]
            log.warning("WhatsApp message %s failed: %s", status.message_id, details["errors"])
        self._audit(
            f"whatsapp.status.{status.status}", subject=f"wamid:{status.message_id}", **details
        )

    def _audit(self, action: str, *, subject: str | None = None, **details: Any) -> None:
        if self.db is not None:
            self.db.audit.record("whatsapp", action, subject=subject, **details)
        else:
            log.info("%s %s %s", action, subject, details)

    # outbound ------------------------------------------------------------------
    def last_inbound_at(self, contact: Contact) -> datetime | None:
        """Latest inbound WhatsApp message time for ``contact`` (storage first)."""
        candidates: list[datetime] = []
        if self._last_inbound_hook is not None:
            hooked = self._last_inbound_hook(contact)
            if hooked is not None:
                candidates.append(ensure_aware(hooked))
        if self.db is not None:
            row = self.db.query_one(
                """SELECT m.created_at FROM messages m JOIN contacts c ON c.id = m.contact_id
                   WHERE c.key = ? AND m.direction = 'in' AND m.channel = ?
                   ORDER BY m.id DESC LIMIT 1""",
                (contact.key, self.name),
            )
            if row is not None:
                candidates.append(ensure_aware(datetime.fromisoformat(row["created_at"])))
        if contact.key in self._inbound_at:
            candidates.append(self._inbound_at[contact.key])
        return max(candidates) if candidates else None

    def in_service_window(self, contact: Contact) -> bool:
        last = self.last_inbound_at(contact)
        if last is None:
            return False
        return self.clock.now() - last < SERVICE_WINDOW - self.settings.window_margin

    def build_payload(self, contact: Contact, message: OutboundMessage) -> dict[str, Any]:
        """The Graph API request body, or raise :class:`LookupError` if none is allowed."""
        if not contact.phone:
            raise LookupError("contact has no phone number")
        to = contact.phone.lstrip("+")
        base: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
        }
        if message.template or not self.in_service_window(contact):
            spec = self._template_for(message)
            if spec is None:
                raise LookupError(
                    "outside_24h_window: no approved template configured "
                    "(set connectors.whatsapp.templates.default in karya.yaml)"
                )
            params = [self._param(p, contact, message) for p in spec.body_params]
            template: dict[str, Any] = {"name": spec.name, "language": {"code": spec.language}}
            if params:
                template["components"] = [
                    {"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}
                ]
            return {**base, "type": "template", "template": template}
        text = message.text
        if len(text) > MAX_TEXT_CHARS:
            log.warning("truncating WhatsApp text from %d to %d chars", len(text), MAX_TEXT_CHARS)
            text = text[: MAX_TEXT_CHARS - 1] + "…"
        return {**base, "type": "text", "text": {"body": text, "preview_url": False}}

    def _template_for(self, message: OutboundMessage) -> TemplateSpec | None:
        templates = self.settings.templates
        if message.template:
            if message.template in templates:
                return templates[message.template]
            # A raw approved template name; language and params from metadata.
            return TemplateSpec(
                name=message.template,
                language=str(message.metadata.get("template_language", "en")),
                body_params=[str(p) for p in message.metadata.get("template_params", [])],
            )
        kind = message.metadata.get("message_type")
        if isinstance(kind, str) and kind in templates:
            return templates[kind]
        return templates.get("default")

    @staticmethod
    def _param(source: str, contact: Contact, message: OutboundMessage) -> str:
        if source == "{text}":
            value = message.text
        elif source == "{name}":
            value = contact.name or "there"
        else:
            value = str(message.metadata.get(source, ""))
        # Template variables may not contain newlines, tabs or 4+ consecutive spaces.
        value = " ".join(value.split())
        return value[:1024]

    async def send(self, contact: Contact, message: OutboundMessage) -> SendReceipt:
        try:
            payload = self.build_payload(contact, message)
        except LookupError as exc:
            return SendReceipt(ok=False, channel=self.name, error=str(exc))
        return await self._post_message(payload)

    async def _post_message(self, payload: dict[str, Any]) -> SendReceipt:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.settings.timeout)
        url = (
            f"{self.settings.base_url.rstrip('/')}/{self.settings.api_version}/"
            f"{self.settings.phone_number_id}/messages"
        )
        headers = {"Authorization": f"Bearer {self.settings.access_token.get_secret_value()}"}
        error = "unknown error"
        for attempt in range(self.settings.max_retries + 1):
            retry_after: float | None = None
            try:
                response = await self._client.post(url, json=payload, headers=headers)
            except httpx.TransportError as exc:
                error = f"network error: {type(exc).__name__}"
                retryable = True
            else:
                if response.is_success:
                    data = _json(response)
                    ids = [m.get("id") for m in data.get("messages") or [] if m.get("id")]
                    return SendReceipt(
                        ok=True, channel=self.name, provider_message_id=ids[0] if ids else None
                    )
                code, error = _graph_error(response)
                retryable = (
                    response.status_code == 429
                    or response.status_code >= 500
                    or code in _THROTTLE_CODES
                )
                retry_after = _retry_after(response)
            if not retryable or attempt == self.settings.max_retries:
                break
            delay = retry_after if retry_after is not None else self._backoff(attempt)
            log.info("WhatsApp send retry %d in %.1fs: %s", attempt + 1, delay, error)
            await self._sleep(delay)
        return SendReceipt(ok=False, channel=self.name, error=error)

    def _backoff(self, attempt: int) -> float:
        delay = self.settings.backoff_base * (2**attempt)
        delay *= 1 + random.random() * 0.25  # noqa: S311 - jitter, not crypto
        return float(min(delay, self.settings.backoff_max))


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _graph_error(response: httpx.Response) -> tuple[int | None, str]:
    err = _json(response).get("error") or {}
    code = err.get("code")
    message = str(err.get("message") or response.reason_phrase or "error")[:300]
    details = (err.get("error_data") or {}).get("details")
    if details:
        message = f"{message} ({str(details)[:200]})"
    code_int = code if isinstance(code, int) else None
    return code_int, f"whatsapp http {response.status_code} code={code_int}: {message}"


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, min(float(value), 60.0))
    except ValueError:
        return None
