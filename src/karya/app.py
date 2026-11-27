"""FastAPI application for ``karya run``: webhooks, owner API and the scheduler.

Routes
------
``GET  /health``                        liveness only: ``{"status": "ok"}`` (public)
``GET  /health/details``                business, loaded packs and workflows (admin)
``/webhooks/<connector>/...``           routers contributed by connectors (public; each
                                        connector verifies its own provider signatures)
``POST /simulator/messages``            send a message as a customer (admin)
``POST /events``                        push a domain event, e.g. appointment.completed (admin)
``GET  /approvals``                     list approvals (admin)
``POST /approvals/{id}/approve``        approve, optionally with edited input (admin)
``POST /approvals/{id}/reject``         reject (admin)
``GET  /runs``                          recent runs with token/cost accounting (admin)
``/dashboard/...``                      owner web dashboard (session login with the admin
                                        token; mounted when the ``dashboard`` extra is
                                        installed, see ``karya.dashboard``)

Admin routes require ``Authorization: Bearer <KARYA_ADMIN_TOKEN>``. If no token is
configured they return 503 rather than running unauthenticated; a token shorter than 24
characters is refused at start-up. Failed attempts are throttled (429) together with
dashboard logins, see :class:`karya.security.FailureLimiter`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from karya.connectors.fakes import SimulatorConnector
from karya.engine import ApprovalError, Engine
from karya.events import Contact, Event
from karya.models import Approval, ApprovalStatus, RunRecord
from karya.scheduler import Scheduler
from karya.security import (
    FailureLimiter,
    check_admin_token,
    constant_time_equals,
    trust_proxy_from_env,
)

__all__ = ["create_app"]

log = logging.getLogger("karya.app")


class SimulatorMessage(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    phone: str = "+919000000999"
    name: str | None = None


class EventIn(BaseModel):
    type: str
    channel: str = "system"
    contact: Contact | None = None
    text: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)


class Decision(BaseModel):
    edited_input: dict[str, Any] | None = None
    note: str | None = None


def create_app(
    engine: Engine,
    *,
    scheduler: Scheduler | None = None,
    admin_token: str | None = None,
    dashboard: bool = True,
    trust_proxy: bool | None = None,
) -> FastAPI:
    """Build the app. Raises :class:`~karya.security.AdminTokenError` for an admin token
    shorter than 24 characters. ``trust_proxy`` (default: ``KARYA_TRUST_PROXY``) keys the
    failed-login throttle by ``X-Forwarded-For``; see :class:`~karya.security.FailureLimiter`.
    """
    check_admin_token(admin_token)
    limiter = FailureLimiter(
        trust_proxy=trust_proxy_from_env() if trust_proxy is None else trust_proxy
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await engine.setup()
        await engine.start()
        task = asyncio.create_task(scheduler.run_forever()) if scheduler else None
        try:
            yield
        finally:
            if scheduler is not None and task is not None:
                scheduler.stop()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await engine.stop()

    app = FastAPI(title="karya", version="0.1.0", lifespan=lifespan)

    def require_admin(
        request: Request, authorization: Annotated[str | None, Header()] = None
    ) -> None:
        if not admin_token:
            raise HTTPException(503, "admin API disabled: set KARYA_ADMIN_TOKEN")
        client = limiter.client_key(request)
        if limiter.blocked(client):
            raise HTTPException(
                429,
                "too many failed attempts; try again later",
                headers={"Retry-After": str(int(limiter.window_seconds))},
            )
        expected = f"Bearer {admin_token}"
        if authorization is None or not constant_time_equals(authorization, expected):
            limiter.record_failure(client)
            engine.db.audit.record("api", "api.auth_failed")
            raise HTTPException(401, "invalid or missing bearer token")
        limiter.clear(client)

    admin = [Depends(require_admin)]

    @app.get("/health")
    async def health() -> dict[str, str]:
        # Public: says nothing about the business, packs or workflows.
        return {"status": "ok"}

    @app.get("/health/details", dependencies=admin)
    async def health_details() -> dict[str, Any]:
        return {
            "status": "ok",
            "business": engine.profile.name,
            "packs": [p.name for p in engine.packs],
            "workflows": sorted(engine.workflows),
        }

    for connector in engine.connectors.connectors():
        router = connector.webhook_router()
        if router is not None:
            app.include_router(router, prefix=f"/webhooks/{connector.name}")

    @app.post("/simulator/messages", dependencies=admin)
    async def simulator_message(body: SimulatorMessage) -> dict[str, Any]:
        if not engine.connectors.has("simulator"):
            raise HTTPException(404, "simulator connector not registered")
        simulator = engine.connectors.get("simulator")
        assert isinstance(simulator, SimulatorConnector)
        contact = Contact(phone=body.phone, name=body.name)
        before = len(simulator.sent)
        result = await engine.handle_event(
            Event(
                channel="simulator", contact=contact, text=body.text, received_at=engine.clock.now()
            )
        )
        return {
            "workflow": result.workflow,
            "run_id": result.run_id,
            "status": result.status,
            "approval_ids": result.approval_ids,
            "replies": [s.message.text for s in simulator.sent[before:]],
        }

    @app.post("/events", dependencies=admin)
    async def push_event(body: EventIn) -> dict[str, Any]:
        result = await engine.handle_event(
            Event(
                type=body.type,
                channel=body.channel,
                contact=body.contact,
                text=body.text,
                raw=body.raw,
                received_at=engine.clock.now(),
            )
        )
        return {
            "event_id": result.event_id,
            "workflow": result.workflow,
            "status": result.status,
            "approval_ids": result.approval_ids,
        }

    @app.get("/approvals", dependencies=admin)
    async def list_approvals(status: ApprovalStatus | None = "pending") -> list[Approval]:
        return engine.db.approvals.list_all(status=status)

    @app.post("/approvals/{approval_id}/approve", dependencies=admin)
    async def approve(approval_id: int, body: Decision) -> Approval:
        try:
            return await engine.approve(
                approval_id, actor="owner:api", edited_input=body.edited_input, note=body.note
            )
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/approvals/{approval_id}/reject", dependencies=admin)
    async def reject(approval_id: int, body: Decision) -> Approval:
        try:
            return await engine.reject(approval_id, actor="owner:api", note=body.note)
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/runs", dependencies=admin)
    async def runs(limit: int = 50) -> list[RunRecord]:
        return [
            r.model_copy(update={"transcript": []})
            for r in engine.db.runs.list_all(limit=min(limit, 500))
        ]

    if dashboard:
        try:
            from karya.dashboard import mount_dashboard
        except ImportError:  # the optional `dashboard` extra (Jinja2) is not installed
            log.info("dashboard disabled: pip install 'karya[dashboard]'")
        else:
            mount_dashboard(app, engine, admin_token=admin_token, limiter=limiter)

    return app
