"""Offline dashboard demo: the clinic pack with a few realistic conversations.

    python -m karya.dashboard.demo            # http://127.0.0.1:8000/dashboard/

No API key is needed. Model turns are scripted (the same mechanism as
``karya simulate --script``), so the data is fake but everything else (routing, approvals,
opt-outs, the outbound gateway and the audit log) is the real engine. Messages typed into
"Try the bot" get a canned reply because there is no model behind them.
"""

from __future__ import annotations

import os
import secrets
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import FastAPI

from karya.app import create_app
from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.compliance import uvicorn_log_config
from karya.engine import Engine
from karya.events import Contact, Event
from karya.llm.base import LLMRequest, LLMResponse, Usage
from karya.llm.scripted import ScriptedProvider
from karya.pack import get_pack
from karya.profile import load_config
from karya.security import AdminTokenError, check_admin_token
from karya.storage import Database

__all__ = ["DemoClock", "build_demo", "main"]

CANNED = (
    "This is the offline demo, so I can only give a canned reply. Start karya with "
    "ANTHROPIC_API_KEY set to chat with the real assistant."
)


class DemoClock(FakeClock):
    """A fake clock while seeding, then real time once :meth:`go_live` is called."""

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self.live = False

    def now(self) -> datetime:
        return datetime.now(UTC) if self.live else super().now()

    def go_live(self) -> None:
        self.live = True


class DemoProvider(ScriptedProvider):
    """Scripted turns first; once they run out, a canned reply instead of an error.

    Token usage is *illustrative* (about four characters per token of the real prompt
    and reply) so the Activity page has numbers to show; no model is called.
    """

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if not self.remaining:
            self.queue({"text": CANNED})
        response = await super().complete(request)
        prompt = sum(len(m.model_dump_json()) for m in request.messages)
        reply = sum(len(c.model_dump_json()) for c in response.content)
        usage = Usage(
            input_tokens=prompt // 4 + 40,
            output_tokens=reply // 4 + 12,
            cache_read_input_tokens=len(request.system) // 4,
        )
        return response.model_copy(update={"usage": usage, "model": request.model})


def _next_open_day(today: date) -> date:
    day = today + timedelta(days=1)
    while day.weekday() >= 5:  # the sample clinic is closed on Sunday, half day Saturday
        day += timedelta(days=1)
    return day


async def seed(engine: Engine, clock: DemoClock, provider: DemoProvider) -> None:
    """Create conversations, runs and approvals that exercise every dashboard page."""
    local_now = engine.profile.local(clock.now())
    day = _next_open_day(local_now.date())
    day_label = f"{day:%A} {day.day} {day:%b}"

    async def say(contact: Contact, text: str, *turns: dict[str, Any], gap: int = 4) -> Any:
        clock.advance(timedelta(minutes=gap))
        provider.queue(*turns)
        return await engine.handle_event(
            Event(channel="whatsapp", contact=contact, text=text, received_at=clock.now())
        )

    priya = Contact(phone="+919000000101", name="Priya Sharma")
    rahul = Contact(phone="+919000000102", name="Rahul Verma")
    sneha = Contact(phone="+919000000103", name="Sneha Iyer")
    imran = Contact(phone="+919000000104", name="Imran Khan")
    kavya = Contact(phone="+919000000105", name="Kavya Nair")

    # A report question the doctor already answered (shows "Recently decided").
    await say(
        sneha,
        "My blood test report came, is the sugar value normal?",
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "medical",
                        "summary": "Sneha Iyer asks whether her blood sugar result is normal.",
                        "draft_reply": "Hi Sneha, Dr. Sharma will look at your report and "
                        "reply here.",
                    },
                }
            ]
        },
        {"text": "I have shared this with Dr. Sharma; she will reply to you here."},
    )
    clock.advance(timedelta(minutes=9))
    pending = engine.pending_approvals()
    await engine.approve(
        pending[-1].id,
        actor="owner:dashboard",
        edited_input={
            **pending[-1].proposed_input,
            "draft_reply": "Hi Sneha, the value is slightly high. Please come in this week "
            "so we can repeat the test fasting.",
        },
    )

    # Hinglish booking, later completed: the feedback request waits for approval.
    await say(
        rahul,
        "Namaste, kal shaam ko appointment mil sakta hai?",
        {"tool_calls": [{"name": "find_free_slots", "input": {"day": day.isoformat()}}]},
        {
            "text": f"Namaste ji! {day_label} ko shaam 5:00, 5:20 aur 5:40 khali hain. "
            "Kaunsa time theek rahega, aur patient ka poora naam?"
        },
    )
    await say(
        rahul,
        "5:20 wala theek hai. Naam Rahul Verma",
        {
            "tool_calls": [
                {
                    "name": "book_appointment",
                    "input": {"start": f"{day.isoformat()}T17:20", "patient_name": "Rahul Verma"},
                }
            ]
        },
        {"text": f"Ho gaya ji! Rahul Verma, {day_label}, shaam 5:20 baje. Dhanyavaad."},
    )

    # Opt-out.
    await say(
        imran,
        "What time do you open on Saturday?",
        {"text": "On Saturday we are open from 10 AM to 1 PM."},
    )
    await say(imran, "STOP", gap=20)

    # FAQ + booking + medical question: the escalation is pending.
    await say(
        priya,
        "Hi! What are your clinic timings and consultation fee?",
        {
            "text": "We are open Monday to Friday 10 AM to 1 PM and 5 to 8 PM, and Saturday "
            "10 AM to 1 PM. The consultation fee is Rs 500; a follow-up within 7 days is Rs 300."
        },
    )
    await say(
        priya,
        f"Can I book for {day:%A} morning? 10:20 for Priya Sharma",
        {
            "tool_calls": [
                {
                    "name": "book_appointment",
                    "input": {"start": f"{day.isoformat()}T10:20", "patient_name": "Priya Sharma"},
                }
            ]
        },
        {"text": f"Done! Priya Sharma is booked for {day_label} at 10:20 AM with Dr. Sharma."},
    )
    await say(
        priya,
        "Also I've had a mild fever since yesterday. Should I take paracetamol before coming?",
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "medical",
                        "summary": "Priya Sharma (booked 10:20): mild fever since yesterday, "
                        "asks whether to take paracetamol before the visit.",
                        "draft_reply": "Hi Priya, Dr. Sharma has seen your message and will "
                        "reply to you here shortly.",
                    },
                }
            ]
        },
        {
            "text": "I can't give medical advice, but I've passed your question to Dr. Sharma "
            "and she will reply here. If you feel very unwell, please call 112."
        },
        gap=6,
    )

    # A complaint, escalated.
    await say(
        kavya,
        "I waited 50 minutes past my slot yesterday and nobody told me anything.",
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "complaint",
                        "summary": "Kavya Nair waited about 50 minutes past her slot yesterday "
                        "without an update.",
                        "draft_reply": "Hi Kavya, we are sorry about the long wait yesterday. "
                        "Dr. Sharma has seen your message and the clinic will call you today.",
                    },
                }
            ]
        },
        {"text": "I'm sorry about that. I have told Dr. Sharma, and the clinic will contact you."},
    )

    # Rahul's visit is completed: the feedback message waits for the doctor.
    clock.advance(timedelta(minutes=12))
    await engine.handle_event(
        Event(
            type="appointment.completed",
            channel="system",
            raw={"appointment_id": "apt_0001"},
            received_at=clock.now(),
        )
    )

    # A short test chat in the simulator.
    clock.advance(timedelta(minutes=3))
    provider.queue({"text": "We are open today until 8 PM. Would you like to book a slot?"})
    await engine.handle_event(
        Event(
            channel="simulator",
            contact=Contact(phone="+919000000999", name="Test customer"),
            text="Are you open this evening?",
            received_at=clock.now(),
        )
    )


def build_demo(admin_token: str) -> tuple[FastAPI, Engine, DemoClock, DemoProvider]:
    """The clinic pack on an in-memory database; call :func:`seed` before serving."""
    pack = get_pack("clinic")
    config = load_config(pack.profile_template)
    clock = DemoClock(datetime.now(UTC) - timedelta(hours=2, minutes=30))
    provider = DemoProvider()
    engine = build_engine(
        config,
        base_dir=pack.root,
        provider=provider,
        clock=clock,
        db=Database(":memory:", clock=clock),
        connectors=default_registry(clock),
    )
    return create_app(engine, admin_token=admin_token), engine, clock, provider


def main() -> None:  # pragma: no cover - manual entry point
    import asyncio

    import uvicorn

    token = os.environ.get("KARYA_ADMIN_TOKEN") or secrets.token_urlsafe(18)
    try:
        check_admin_token(token)
    except AdminTokenError as exc:
        raise SystemExit(str(exc)) from exc
    app, engine, clock, provider = build_demo(token)

    async def prepare() -> None:
        await engine.setup()
        await engine.start()
        await seed(engine, clock, provider)

    asyncio.run(prepare())
    clock.go_live()
    host = os.environ.get("KARYA_DEMO_HOST", "127.0.0.1")
    port = int(os.environ.get("KARYA_DEMO_PORT", "8000"))
    print(f"karya dashboard demo: http://{host}:{port}/dashboard/")
    if "KARYA_ADMIN_TOKEN" not in os.environ:
        print(f"sign in with this one-time token: {token}")
    uvicorn.run(app, host=host, port=port, log_level="warning", log_config=uvicorn_log_config())


if __name__ == "__main__":  # pragma: no cover
    main()
