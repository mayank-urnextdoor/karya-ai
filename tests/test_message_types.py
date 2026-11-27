"""``message_type``: from pack sends and ``send_message`` through the gateway to WhatsApp."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from conftest import CUSTOMER, START, EngineFactory
from karya.builtin_tools import SendMessageInput
from karya.clock import FakeClock
from karya.connectors.base import ConnectorRegistry
from karya.connectors.fakes import FakeEmailConnector, SimulatorConnector
from karya.connectors.stores import NewCalendarEvent
from karya.connectors.whatsapp import TemplateSpec, WhatsAppCloudConnector, WhatsAppSettings
from karya.engine import Engine
from karya.llm.scripted import ScriptedProvider
from karya.outbound import MESSAGE_TYPES, check_message_type
from karya.pack import get_pack
from karya.profile import ComplianceSettings, QuietHours, load_config
from karya.storage import Database


def _sent(registry: ConnectorRegistry) -> list[Any]:
    return list(registry.get("whatsapp").sent)  # type: ignore[attr-defined]


# ------------------------------------------------------------------------ gateway
async def test_gateway_puts_message_type_in_metadata(
    make_engine: EngineFactory, registry: ConnectorRegistry
) -> None:
    engine = make_engine()
    outcome = await engine.outbound.send(
        CUSTOMER,
        "Your order is ready",
        channel="whatsapp",
        proactive=True,
        message_type="order_update",
        metadata={"order_id": "A1"},
    )
    assert outcome.delivered
    await engine.outbound.send(CUSTOMER, "plain reply", channel="whatsapp", proactive=False)
    first, second = _sent(registry)
    assert first.message.metadata == {"message_type": "order_update", "order_id": "A1"}
    assert second.message.metadata == {}
    with pytest.raises(ValueError, match="invalid message_type"):
        await engine.outbound.send(
            CUSTOMER, "x", channel="whatsapp", proactive=True, message_type="Bad Type!"
        )


async def test_message_type_survives_quiet_hours_outbox(
    make_engine: EngineFactory, registry: ConnectorRegistry, clock: FakeClock, db: Database
) -> None:
    engine = make_engine(compliance=ComplianceSettings(quiet_hours=QuietHours()))
    clock.set(START.replace(hour=17))  # 22:30 IST: quiet hours
    outcome = await engine.outbound.send(
        CUSTOMER, "Reminder", channel="whatsapp", proactive=True, message_type="fee_reminder"
    )
    assert outcome.status == "deferred"
    assert db.outbox.list_all()[0].message_type == "fee_reminder"
    clock.advance(timedelta(hours=12))
    flushed = await engine.outbound.flush_outbox()
    assert [o.status for o in flushed] == ["sent"]
    assert _sent(registry)[-1].message.metadata == {"message_type": "fee_reminder"}


def test_outbox_column_is_added_to_old_databases(tmp_path: Any) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE outbox (id INTEGER PRIMARY KEY, contact_id INTEGER NOT NULL,
           channel TEXT NOT NULL, text TEXT NOT NULL, not_before TEXT NOT NULL,
           status TEXT NOT NULL, reason TEXT, workflow TEXT, created_at TEXT NOT NULL)"""
    )
    conn.commit()
    conn.close()
    db = Database(path)
    try:
        columns = {r["name"] for r in db.query("PRAGMA table_info(outbox)")}
        assert "message_type" in columns
    finally:
        db.close()


# ---------------------------------------------------------------- send_message tool
def test_send_message_input_validates_message_type() -> None:
    args = SendMessageInput(phone="+919000000101", text="hi", message_type="marketing")
    assert args.message_type == "marketing"
    with pytest.raises(ValidationError):
        SendMessageInput(phone="+919000000101", text="hi", message_type="DROP TABLE")
    assert check_message_type(None) is None
    assert "appointment_reminder" in MESSAGE_TYPES


async def test_send_message_tool_passes_message_type(
    make_engine: EngineFactory, registry: ConnectorRegistry, provider: ScriptedProvider
) -> None:
    engine = make_engine()
    wf = engine.workflows["testpack.support"]
    ctx = engine.tool_context(
        wf, contact=CUSTOMER, thread_id=None, channel="whatsapp", event=None, run_id=None
    )
    tool = engine.tools["send_message"]
    await tool(
        ctx,
        tool.parse(
            {"phone": CUSTOMER.phone, "text": "Back in stock!", "message_type": "back_in_stock"}
        ),
    )
    assert _sent(registry)[-1].message.metadata["message_type"] == "back_in_stock"


# ------------------------------------------------------------ packs -> WhatsApp templates
class Graph:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(self.bodies)}"}]})


def _whatsapp(graph: Graph, db: Database, clock: FakeClock) -> WhatsAppCloudConnector:
    settings = WhatsAppSettings(
        phone_number_id="1065",
        access_token="token",
        app_secret="secret",
        verify_token="verify",
        templates={
            "appointment_reminder": TemplateSpec(
                name="appt_reminder", language="en", body_params=["{name}"]
            ),
            "feedback_request": TemplateSpec(name="visit_feedback", language="en"),
            "default": TemplateSpec(name="karya_update", body_params=["{text}"]),
        },
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(graph))
    return WhatsAppCloudConnector(settings, db=db, clock=clock, client=client)


async def test_clinic_reminder_and_feedback_use_their_whatsapp_templates() -> None:
    pack = get_pack("clinic")
    config = load_config(pack.profile_template)
    clock = FakeClock(START)  # Monday 10:00 IST
    db = Database(":memory:", clock=clock)
    graph = Graph()
    registry = ConnectorRegistry()
    registry.register(SimulatorConnector(clock=clock))
    registry.register(_whatsapp(graph, db, clock))
    registry.register(FakeEmailConnector(clock=clock))
    engine = Engine(
        profile=config.business,
        packs=[pack],
        db=db,
        provider=ScriptedProvider(),
        connectors=registry,
        clock=clock,
        compliance=config.compliance,
        workflow_overrides=config.workflows,
    )
    await engine.setup()
    tz = config.business.tz
    start = datetime(2026, 12, 8, 11, 0, tzinfo=tz)  # tomorrow
    created = await registry.calendar.create_event(
        NewCalendarEvent(
            title="Consultation",
            start=start,
            end=start + timedelta(minutes=20),
            attendee_name="Ravi Kumar",
            attendee_phone="+919000000555",
        )
    )
    # never wrote to us: outside the 24-hour window, so a template is required
    await engine.run_scheduled("clinic.reminders", clock.now())
    reminder = graph.bodies[-1]
    assert reminder["type"] == "template"
    assert reminder["template"]["name"] == "appt_reminder"
    assert reminder["template"]["components"][0]["parameters"] == [
        {"type": "text", "text": "Ravi Kumar"}
    ]

    clock.advance(timedelta(days=1, hours=2))
    result = await engine.handle_event(
        _event("appointment.completed", {"appointment_id": created.id}, clock)
    )
    for approval_id in result.approval_ids:
        await engine.approve(approval_id)
    assert graph.bodies[-1]["template"]["name"] == "visit_feedback"
    await engine.stop()


def _event(kind: str, raw: dict[str, Any], clock: FakeClock) -> Any:
    from karya.events import Event

    return Event(type=kind, channel="system", raw=raw, received_at=clock.now())


@pytest.mark.parametrize(
    ("pack_name", "script", "expected"),
    [
        ("clinic", "english", {"appointment_reminder"}),
        ("salon", "english", {"appointment_reminder"}),
        ("real_estate", "english", {"appointment_reminder"}),
        ("logistics", "english", {"delivery_update"}),
    ],
)
async def test_demo_proactive_sends_carry_a_message_type(
    pack_name: str, script: str, expected: set[str]
) -> None:
    from karya.demo import load_demo, run_demo

    pack = get_pack(pack_name)
    result = await run_demo(pack, load_demo(pack.demo_scripts()[script]))
    types = {s.message.metadata.get("message_type") for s in result.sent} - {None}
    assert expected <= types, types
    assert types <= set(MESSAGE_TYPES), types
