"""WhatsApp Cloud API connector: signatures, webhook parsing, 24h window, retries.

Fully offline: Graph API calls go to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from conftest import CUSTOMER, make_pack
from karya.clock import FakeClock
from karya.connectors.base import ConnectorRegistry, OutboundMessage
from karya.connectors.fakes import FakeEmailConnector, SimulatorConnector
from karya.connectors.whatsapp import (
    TemplateSpec,
    WhatsAppCloudConnector,
    WhatsAppConfigError,
    WhatsAppSettings,
    parse_webhook,
    verify_signature,
)
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.scripted import ScriptedProvider
from karya.profile import BusinessProfile, ComplianceSettings, LLMSettings
from karya.storage import Database

SECRET = "app-secret-123"
TOKEN = "EAAG-secret-access-token"
PHONE_ID = "106540352242922"


# ------------------------------------------------------------------ fixtures/helpers
def settings(**overrides: Any) -> WhatsAppSettings:
    values: dict[str, Any] = {
        "phone_number_id": PHONE_ID,
        "access_token": TOKEN,
        "app_secret": SECRET,
        "verify_token": "verify-me",
        "backoff_base": 0.01,
    }
    values.update(overrides)
    return WhatsAppSettings.model_validate(values)


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def envelope(
    messages: list[dict[str, Any]] | None = None,
    statuses: list[dict[str, Any]] | None = None,
    phone_number_id: str = PHONE_ID,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "15550783881", "phone_number_id": phone_number_id},
    }
    if messages is not None:
        value["contacts"] = [{"profile": {"name": "Priya"}, "wa_id": "919000000101"}]
        value["messages"] = messages
    if statuses is not None:
        value["statuses"] = statuses
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": value}]}],
    }


def text_msg(body: str = "Hello, are you open today?", wamid: str = "wamid.A1") -> dict[str, Any]:
    return {
        "from": "919000000101",
        "id": wamid,
        "timestamp": "1796620200",
        "type": "text",
        "text": {"body": body},
    }


class Graph:
    """Records Graph API calls and replays scripted responses."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = (
            self.responses.pop(0)
            if self.responses
            else httpx.Response(200, json={"messages": [{"id": "wamid.OUT"}]})
        )
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def ok(wamid: str = "wamid.OUT") -> httpx.Response:
    return httpx.Response(200, json={"messages": [{"id": wamid, "message_status": "accepted"}]})


def graph_error(status: int, code: int, message: str = "boom") -> httpx.Response:
    return httpx.Response(
        status,
        json={"error": {"message": message, "type": "OAuthException", "code": code}},
    )


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_connector(
    graph: Graph | None = None,
    *,
    db: Database | None = None,
    clock: FakeClock | None = None,
    sleeps: Sleeps | None = None,
    **overrides: Any,
) -> WhatsAppCloudConnector:
    client = httpx.AsyncClient(transport=httpx.MockTransport(graph or Graph()))
    return WhatsAppCloudConnector(
        settings(**overrides), db=db, clock=clock, client=client, sleep=sleeps or Sleeps()
    )


def app_for(connector: WhatsAppCloudConnector) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(connector.webhook_router(), prefix="/webhooks/whatsapp")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


class Sink:
    def __init__(self) -> None:
        self.events: list[Event] = []

    async def __call__(self, event: Event) -> None:
        self.events.append(event)


# ------------------------------------------------------------------------- signature
def test_verify_signature_valid_invalid_missing() -> None:
    body = b'{"object":"whatsapp_business_account"}'
    assert verify_signature(body, sign(body), SECRET)
    assert not verify_signature(body, sign(body, "other-secret"), SECRET)
    assert not verify_signature(body + b" ", sign(body), SECRET)
    assert not verify_signature(body, None, SECRET)
    assert not verify_signature(body, "", SECRET)
    assert not verify_signature(body, sign(body).removeprefix("sha256="), SECRET)
    assert not verify_signature(body, sign(body), "")


async def test_webhook_rejects_unsigned_and_badly_signed_posts() -> None:
    connector = make_connector()
    sink = Sink()
    await connector.start(sink)
    body = json.dumps(envelope([text_msg()])).encode()
    async with app_for(connector) as http:
        missing = await http.post("/webhooks/whatsapp", content=body)
        bad = await http.post(
            "/webhooks/whatsapp",
            content=body,
            headers={"X-Hub-Signature-256": sign(body, "wrong")},
        )
    await connector.drain()
    assert missing.status_code == 401
    assert bad.status_code == 401
    assert sink.events == []


async def test_webhook_verification_handshake() -> None:
    connector = make_connector()
    async with app_for(connector) as http:
        good = await http.get(
            "/webhooks/whatsapp",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "verify-me",
                "hub.challenge": "42",
            },
        )
        wrong = await http.get(
            "/webhooks/whatsapp",
            params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "42"},
        )
        mode = await http.get(
            "/webhooks/whatsapp",
            params={"hub.mode": "other", "hub.verify_token": "verify-me", "hub.challenge": "42"},
        )
    assert (good.status_code, good.text) == (200, "42")
    assert wrong.status_code == 403
    assert mode.status_code == 403


async def test_signed_webhook_dispatches_once_per_message_id(db: Database) -> None:
    connector = make_connector(db=db)
    sink = Sink()
    await connector.start(sink)
    body = json.dumps(envelope([text_msg()])).encode()
    headers = {"X-Hub-Signature-256": sign(body)}
    async with app_for(connector) as http:
        first = await http.post("/webhooks/whatsapp", content=body, headers=headers)
        again = await http.post("/webhooks/whatsapp", content=body, headers=headers)
        garbage = b"not json"
        invalid = await http.post(
            "/webhooks/whatsapp", content=garbage, headers={"X-Hub-Signature-256": sign(garbage)}
        )
    await connector.drain()
    assert first.json() == {"ok": True, "accepted": 1}
    assert again.json() == {"ok": True, "accepted": 0}
    assert invalid.status_code == 400
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event.channel == "whatsapp"
    assert event.contact == Contact(phone="+919000000101", name="Priya")
    assert event.text == "Hello, are you open today?"
    assert event.thread_id == "whatsapp:phone:+919000000101"
    assert event.raw["message_id"] == "wamid.A1"

    # Dedupe survives a restart because ids are kept in the database KV store.
    fresh = make_connector(db=db)
    await fresh.start(sink)
    assert await fresh.handle_payload(json.loads(body)) == 0


# --------------------------------------------------------------------------- parsing
def test_parse_interactive_button_media_location_and_skips() -> None:
    messages = [
        {
            "from": "919000000101",
            "id": "wamid.B",
            "timestamp": "1796620200",
            "type": "interactive",
            "interactive": {
                "type": "button_reply",
                "button_reply": {"id": "confirm", "title": "Confirm"},
            },
            "context": {"from": "15550783881", "id": "wamid.OUT"},
        },
        {
            "from": "919000000101",
            "id": "wamid.L",
            "timestamp": "1796620200",
            "type": "interactive",
            "interactive": {
                "type": "list_reply",
                "list_reply": {"id": "slot_1020", "title": "10:20", "description": "Tue"},
            },
        },
        {
            "from": "919000000101",
            "id": "wamid.T",
            "timestamp": "1796620200",
            "type": "button",
            "button": {"text": "Yes, remind me", "payload": "REMIND_YES"},
        },
        {
            "from": "919000000101",
            "id": "wamid.I",
            "timestamp": "1796620200",
            "type": "image",
            "image": {"id": "MEDIA1", "mime_type": "image/jpeg", "caption": "my report"},
        },
        {
            "from": "919000000101",
            "id": "wamid.D",
            "timestamp": "1796620200",
            "type": "document",
            "document": {"id": "MEDIA2", "mime_type": "application/pdf", "filename": "rx.pdf"},
        },
        {
            "from": "919000000101",
            "id": "wamid.G",
            "timestamp": "1796620200",
            "type": "location",
            "location": {"latitude": 28.4, "longitude": 77.0, "name": "Clinic"},
        },
        {"from": "919000000101", "id": "wamid.U", "timestamp": "1", "type": "unsupported"},
        {"from_user_id": "IN.123", "id": "wamid.NOPHONE", "type": "text", "text": {"body": "x"}},
    ]
    parsed = parse_webhook(envelope(messages), phone_number_id=PHONE_ID)
    by_id = {m.message_id: m for m in parsed.messages}
    assert by_id["wamid.B"].text == "Confirm"
    assert by_id["wamid.B"].raw["reply_id"] == "confirm"
    assert by_id["wamid.B"].raw["reply_to"] == "wamid.OUT"
    assert by_id["wamid.L"].text == "10:20"
    assert by_id["wamid.T"].text == "Yes, remind me"
    assert by_id["wamid.T"].raw["button_payload"] == "REMIND_YES"
    image = by_id["wamid.I"]
    assert image.text == "my report"
    assert image.attachments[0].kind == "image"
    assert image.attachments[0].url == "whatsapp-media:MEDIA1"
    assert image.raw["media_id"] == "MEDIA1"
    doc = by_id["wamid.D"].attachments[0]
    assert (doc.kind, doc.filename, doc.mime_type) == ("document", "rx.pdf", "application/pdf")
    assert by_id["wamid.G"].attachments[0].url == "geo:28.4,77.0"
    assert {s["id"] for s in parsed.skipped} == {"wamid.U", "wamid.NOPHONE"}


def test_parse_ignores_other_numbers_and_other_objects() -> None:
    other = parse_webhook(envelope([text_msg()], phone_number_id="999"), phone_number_id=PHONE_ID)
    assert other.messages == []
    assert parse_webhook({"object": "page"}).messages == []


async def test_statuses_are_audited_without_full_phone(db: Database) -> None:
    connector = make_connector(db=db)
    await connector.start(Sink())
    statuses = [
        {
            "id": "wamid.OUT1",
            "status": "sent",
            "timestamp": "1796620200",
            "recipient_id": "919000000101",
        },
        {
            "id": "wamid.OUT1",
            "status": "delivered",
            "timestamp": "1796620201",
            "recipient_id": "919000000101",
        },
        {
            "id": "wamid.OUT1",
            "status": "read",
            "timestamp": "1796620202",
            "recipient_id": "919000000101",
        },
        {
            "id": "wamid.OUT2",
            "status": "failed",
            "timestamp": "1796620203",
            "recipient_id": "919000000101",
            "errors": [{"code": 131047, "title": "Re-engagement message"}],
        },
    ]
    assert await connector.handle_payload(envelope(statuses=statuses)) == 0
    entries = db.audit.list_all(action_prefix="whatsapp.status")
    actions = sorted(e.action for e in entries)
    assert actions == [
        "whatsapp.status.delivered",
        "whatsapp.status.failed",
        "whatsapp.status.read",
        "whatsapp.status.sent",
    ]
    failed = next(e for e in entries if e.action == "whatsapp.status.failed")
    assert failed.subject == "wamid:wamid.OUT2"
    assert failed.details["errors"] == [{"code": 131047, "title": "Re-engagement message"}]
    assert failed.details["recipient"] == "..0101"
    assert "919000000101" not in json.dumps([e.details for e in entries])


# ---------------------------------------------------------------- 24h window/template
def _inbound(db: Database, contact: Contact = CUSTOMER) -> None:
    record = db.contacts.upsert(contact)
    db.messages.add(f"whatsapp:{contact.key}", record.id, "in", "whatsapp", "hi")


async def test_text_inside_window_template_outside(db: Database, clock: FakeClock) -> None:
    graph = Graph()
    connector = make_connector(
        graph,
        db=db,
        clock=clock,
        templates={"default": TemplateSpec(name="karya_update", body_params=["{name}", "{text}"])},
    )
    _inbound(db)
    clock.advance(timedelta(hours=23))
    inside = await connector.send(CUSTOMER, OutboundMessage(text="Your slot is 10:20."))
    clock.advance(timedelta(hours=2))
    outside = await connector.send(CUSTOMER, OutboundMessage(text="Reminder:\n tomorrow 10:20"))
    assert inside.ok and outside.ok
    assert inside.provider_message_id == "wamid.OUT"
    text_body, template_body = graph.bodies
    assert text_body == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": "919000000101",
        "type": "text",
        "text": {"body": "Your slot is 10:20.", "preview_url": False},
    }
    assert template_body["type"] == "template"
    assert template_body["template"] == {
        "name": "karya_update",
        "language": {"code": "en"},
        "components": [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": "Priya"},
                    {"type": "text", "text": "Reminder: tomorrow 10:20"},
                ],
            }
        ],
    }
    request = graph.requests[0]
    assert request.url.path == f"/v26.0/{PHONE_ID}/messages"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


async def test_window_margin_closes_window_early(db: Database, clock: FakeClock) -> None:
    graph = Graph()
    connector = make_connector(graph, db=db, clock=clock)
    _inbound(db)
    clock.advance(timedelta(hours=23, minutes=56))
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="late reply"))
    assert not receipt.ok
    assert receipt.error is not None and receipt.error.startswith("outside_24h_window")
    assert graph.requests == []


async def test_no_inbound_ever_requires_template(db: Database, clock: FakeClock) -> None:
    graph = Graph()
    connector = make_connector(graph, db=db, clock=clock)
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="hello"))
    assert not receipt.ok and "outside_24h_window" in (receipt.error or "")
    assert graph.requests == []
    no_phone = await connector.send(Contact(email="a@b.c"), OutboundMessage(text="x"))
    assert no_phone.error == "contact has no phone number"


async def test_message_type_and_explicit_templates(db: Database, clock: FakeClock) -> None:
    graph = Graph()
    connector = make_connector(
        graph,
        db=db,
        clock=clock,
        templates={
            "reminder": TemplateSpec(name="appt_reminder", language="hi", body_params=["when"]),
            "default": TemplateSpec(name="karya_update", body_params=["{text}"]),
        },
    )
    _inbound(db)  # inside the window, but an explicit template still wins
    await connector.send(
        CUSTOMER,
        OutboundMessage(text="x", template="reminder", metadata={"when": "Tue 10:20"}),
    )
    await connector.send(
        CUSTOMER,
        OutboundMessage(
            text="x",
            template="hello_world",
            metadata={"template_language": "en_US", "template_params": []},
        ),
    )
    clock.advance(timedelta(days=2))
    await connector.send(
        CUSTOMER, OutboundMessage(text="x", metadata={"message_type": "reminder", "when": "Wed"})
    )
    first, second, third = (b["template"] for b in graph.bodies)
    assert first["name"] == "appt_reminder"
    assert first["language"] == {"code": "hi"}
    assert first["components"][0]["parameters"] == [{"type": "text", "text": "Tue 10:20"}]
    assert second == {"name": "hello_world", "language": {"code": "en_US"}}
    assert third["components"][0]["parameters"] == [{"type": "text", "text": "Wed"}]


async def test_last_inbound_from_webhook_without_db(clock: FakeClock) -> None:
    graph = Graph()
    connector = make_connector(graph, clock=clock)
    await connector.start(Sink())
    msg = text_msg()
    msg["timestamp"] = str(int(clock.now().timestamp()))
    await connector.handle_payload(envelope([msg]))
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="reply"))
    assert receipt.ok
    assert graph.bodies[0]["type"] == "text"


async def test_long_text_is_truncated(db: Database, clock: FakeClock) -> None:
    graph = Graph()
    connector = make_connector(graph, db=db, clock=clock)
    _inbound(db)
    await connector.send(CUSTOMER, OutboundMessage(text="a" * 5000))
    assert len(graph.bodies[0]["text"]["body"]) == 4096


# --------------------------------------------------------------------------- retries
@pytest.mark.parametrize(
    ("responses", "succeeds", "calls"),
    [
        ([httpx.Response(429, headers={"Retry-After": "2"}), ok()], True, 2),
        ([graph_error(500, 1), graph_error(503, 2), ok()], True, 3),
        ([graph_error(400, 130429, "Rate limit hit"), ok()], True, 2),
        ([httpx.ConnectError("down"), ok()], True, 2),
        ([graph_error(400, 131026, "Message undeliverable")], False, 1),
        ([graph_error(401, 190, "Invalid OAuth access token")], False, 1),
        ([graph_error(500, 1)] * 5, False, 4),
    ],
)
async def test_retry_policy(
    db: Database,
    clock: FakeClock,
    responses: list[httpx.Response | Exception],
    succeeds: bool,
    calls: int,
) -> None:
    graph = Graph(*responses)
    sleeps = Sleeps()
    connector = make_connector(graph, db=db, clock=clock, sleeps=sleeps, max_retries=3)
    _inbound(db)
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="hi"))
    assert receipt.ok is succeeds
    assert len(graph.requests) == calls
    assert len(sleeps.calls) == calls - 1
    if responses and isinstance(responses[0], httpx.Response) and responses[0].status_code == 429:
        assert sleeps.calls == [2.0]
    if not succeeds:
        assert receipt.error is not None
        assert TOKEN not in receipt.error


async def test_error_receipt_and_logs_never_contain_secrets(
    db: Database, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    graph = Graph(graph_error(400, 131008, "Required parameter is missing"))
    connector = make_connector(graph, db=db, clock=clock)
    _inbound(db)
    receipt = await connector.send(CUSTOMER, OutboundMessage(text="hi"))
    assert receipt.error == "whatsapp http 400 code=131008: Required parameter is missing"
    assert TOKEN not in caplog.text and SECRET not in caplog.text
    assert TOKEN not in repr(connector.settings) and SECRET not in repr(connector.settings)


# ---------------------------------------------------------------------------- config
def test_settings_from_env_and_secret_guard() -> None:
    env = {
        "WHATSAPP_PHONE_NUMBER_ID": PHONE_ID,
        "WHATSAPP_ACCESS_TOKEN": TOKEN,
        "WHATSAPP_APP_SECRET": SECRET,
        "WHATSAPP_VERIFY_TOKEN": "v",
        "WHATSAPP_API_VERSION": "v25.0",
    }
    loaded = WhatsAppSettings.from_env(
        env, templates={"default": {"name": "karya_update", "body_params": ["{text}"]}}
    )
    assert loaded.api_version == "v25.0"
    assert loaded.access_token.get_secret_value() == TOKEN
    assert loaded.templates["default"].name == "karya_update"
    with pytest.raises(WhatsAppConfigError, match="WHATSAPP_APP_SECRET"):
        WhatsAppSettings.from_env({k: v for k, v in env.items() if k != "WHATSAPP_APP_SECRET"})
    with pytest.raises(WhatsAppConfigError, match="environment"):
        WhatsAppSettings.from_env(env, access_token="in-yaml")


# ------------------------------------------------------------------- engine end-to-end
async def test_webhook_to_engine_reply_round_trip(
    profile: BusinessProfile, provider: ScriptedProvider, db: Database, clock: FakeClock
) -> None:
    graph = Graph()
    connector = make_connector(graph, db=db, clock=clock)
    registry = ConnectorRegistry()
    registry.register(SimulatorConnector(clock=clock))
    registry.register(connector)
    registry.register(FakeEmailConnector(clock=clock))
    engine = Engine(
        profile=profile,
        packs=[make_pack()],
        db=db,
        provider=provider,
        connectors=registry,
        clock=clock,
        compliance=ComplianceSettings(),
        llm=LLMSettings(model="scripted", max_steps=4),
    )
    await engine.start()
    provider.queue({"text": "We are open 10:00-13:00 today."})

    body = json.dumps(envelope([text_msg("what are your timings?")])).encode()
    async with app_for(connector) as http:
        response = await http.post(
            "/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)}
        )
    await connector.drain()
    await engine.stop()
    assert response.status_code == 200
    assert [b["text"]["body"] for b in graph.bodies] == ["We are open 10:00-13:00 today."]
    assert graph.bodies[0]["to"] == "919000000101"


async def test_background_dispatch_concurrency_is_bounded() -> None:
    connector = make_connector(max_concurrent_events=2)
    release = asyncio.Event()
    active = peak = 0

    async def slow_sink(event: Event) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await release.wait()
        active -= 1

    await connector.start(slow_sink)
    payload = envelope([text_msg(f"hi {i}", wamid=f"wamid.B{i}") for i in range(6)])
    assert await connector.handle_payload(payload, background=True) == 6
    for _ in range(5):
        await asyncio.sleep(0)
    assert peak == 2
    release.set()
    await connector.drain()
    assert peak == 2 and active == 0


def test_non_ascii_signature_header_is_rejected() -> None:
    assert not verify_signature(b"{}", "sha256=é", SECRET)
