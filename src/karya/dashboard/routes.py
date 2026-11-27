"""Dashboard routes (server-rendered Jinja2 + HTMX).

Every page works without JavaScript (plain forms and redirects); with HTMX loaded, the
approval, workflow, reply and simulator forms update in place.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from karya.connectors.fakes import RecordingConnector, SimulatorConnector
from karya.dashboard import views
from karya.dashboard.auth import (
    CSRF_FIELD,
    LOGIN_CSRF_COOKIE,
    SESSION_COOKIE,
    Session,
    SessionStore,
    csrf_ok,
    same_origin,
)
from karya.engine import ApprovalError, Engine
from karya.events import Contact, Event
from karya.security import FailureLimiter, constant_time_equals

__all__ = ["DASHBOARD_PREFIX", "mount_dashboard"]

log = logging.getLogger("karya.dashboard")

DASHBOARD_PREFIX = "/dashboard"
HERE = Path(__file__).parent
MAX_FORM_BYTES = 64 * 1024
SIMULATOR_CONTACT = Contact(phone="+919000000999", name="Test customer")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}


class _LoginRequiredError(Exception):
    def __init__(self, location: str) -> None:
        self.location = location


def mount_dashboard(
    app: FastAPI,
    engine: Engine,
    *,
    admin_token: str | None,
    limiter: FailureLimiter | None = None,
) -> SessionStore:
    """Mount the owner dashboard at ``/dashboard`` (and redirect ``/`` to it).

    ``limiter`` throttles failed logins; pass the admin API's so both share one budget.
    """
    store = SessionStore(admin_token=admin_token, limiter=limiter or FailureLimiter())
    app.state.dashboard_path = DASHBOARD_PREFIX
    app.mount(
        f"{DASHBOARD_PREFIX}/static",
        StaticFiles(directory=HERE / "static"),
        name="dashboard-static",
    )
    app.include_router(_router(engine, store), prefix=DASHBOARD_PREFIX)

    async def to_login(_: Request, exc: Exception) -> Response:
        assert isinstance(exc, _LoginRequiredError)
        return RedirectResponse(exc.location, status_code=303, headers=SECURITY_HEADERS)

    app.add_exception_handler(_LoginRequiredError, to_login)

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(f"{DASHBOARD_PREFIX}/", status_code=307)

    return store


def _environment(engine: Engine) -> Environment:
    env = Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=select_autoescape(("html",), default=True),
        trim_blocks=True,
        lstrip_blocks=True,
    )

    def when(value: datetime | None, fmt: str = "%a %d %b, %H:%M") -> str:
        return "" if value is None else engine.profile.local(value).strftime(fmt)

    def ago(value: datetime | None) -> str:
        if value is None:
            return ""
        seconds = int((engine.clock.now() - value).total_seconds())
        if seconds < 60:
            return "just now"
        if seconds < 3600:
            return f"{seconds // 60} min ago"
        if seconds < 86400:
            return f"{seconds // 3600} h ago"
        return when(value, "%d %b")

    env.filters.update(
        when=when,
        ago=ago,
        humanize=views.humanize,
        channel=views.channel_label,
        usd=lambda v: f"${v:.4f}" if v else "$0",
        path=lambda v: quote(str(v), safe=""),
        tojson_pretty=lambda v: json.dumps(v, ensure_ascii=False, indent=2, default=str),
    )
    env.globals.update(
        step_text=views.step_text,
        step_args=views.step_args,
        sender_label=views.sender_label,
        prefix=DASHBOARD_PREFIX,
        csrf_field=CSRF_FIELD,
        status_tone={
            "completed": "ok",
            "failed": "danger",
            "refused": "danger",
            "max_steps": "warn",
            "truncated": "warn",
            "running": "info",
        },
    )
    return env


async def _form(request: Request) -> dict[str, str]:
    body = await request.body()
    if not body:
        return {}
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        raise HTTPException(415, "expected a form submission")
    if len(body) > MAX_FORM_BYTES:
        raise HTTPException(413, "form too large")
    parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {k: v[-1] for k, v in parsed.items()}


def _router(engine: Engine, store: SessionStore) -> APIRouter:
    env = _environment(engine)
    router = APIRouter(include_in_schema=False)

    def is_htmx(request: Request) -> bool:
        return request.headers.get("hx-request") == "true"

    def render(
        name: str,
        request: Request,
        session: Session | None,
        status_code: int = 200,
        **context: Any,
    ) -> HTMLResponse:
        template = env.get_template(name)
        html = template.render(
            request_path=request.url.path,
            csrf=session.csrf if session else "",
            authed=session is not None,
            business=engine.profile.name,
            pending_count=len(engine.pending_approvals()) if session else 0,
            **context,
        )
        return HTMLResponse(html, status_code=status_code, headers=SECURITY_HEADERS)

    def secure(request: Request) -> bool:
        return request.url.scheme == "https"

    def page_session(request: Request) -> Session:
        session = store.load(request.cookies.get(SESSION_COOKIE))
        if session is None:
            raise _LoginRequiredError(f"{DASHBOARD_PREFIX}/login")
        return session

    async def post_session(request: Request) -> tuple[Session, dict[str, str]]:
        session = store.load(request.cookies.get(SESSION_COOKIE))
        if session is None:
            raise HTTPException(
                401, "please sign in again", headers={"HX-Redirect": f"{DASHBOARD_PREFIX}/login"}
            )
        form = await _form(request)
        if not same_origin(request) or not csrf_ok(request, session, form):
            engine.db.audit.record("dashboard", "dashboard.csrf_rejected", path=request.url.path)
            raise HTTPException(403, "invalid or missing CSRF token")
        return session, form

    def redirect(location: str) -> RedirectResponse:
        return RedirectResponse(location, status_code=303, headers=SECURITY_HEADERS)

    # ----------------------------------------------------------------- auth
    @router.get("/login")
    async def login_page(request: Request) -> Response:
        if not store.enabled:
            return render("setup.html", request, None, status_code=503)
        if store.load(request.cookies.get(SESSION_COOKIE)) is not None:
            return redirect(f"{DASHBOARD_PREFIX}/")
        return _login_form(request)

    def _login_form(request: Request, error: str | None = None, status: int = 200) -> Response:
        token = secrets.token_urlsafe(24)
        response = render(
            "login.html", request, None, status_code=status, login_csrf=token, error=error
        )
        response.set_cookie(
            LOGIN_CSRF_COOKIE,
            token,
            httponly=True,
            samesite="strict",
            secure=secure(request),
            path=DASHBOARD_PREFIX,
            max_age=1800,
        )
        return response

    @router.post("/login")
    async def login(request: Request) -> Response:
        if not store.enabled:
            return render("setup.html", request, None, status_code=503)
        form = await _form(request)
        cookie = request.cookies.get(LOGIN_CSRF_COOKIE, "")
        field_value = form.get(CSRF_FIELD, "")
        if not cookie or not same_origin(request) or not constant_time_equals(cookie, field_value):
            return _login_form(request, "Your sign-in form expired. Please try again.", 403)
        client = store.limiter.client_key(request)
        if store.limiter.blocked(client):
            engine.db.audit.record("dashboard", "dashboard.login_throttled")
            return _login_form(request, "Too many attempts. Wait a few minutes and try again.", 429)
        if not store.check_token(form.get("token", "")):
            store.limiter.record_failure(client)
            engine.db.audit.record("dashboard", "dashboard.login_failed")
            return _login_form(request, "That access token is not right.", 401)
        store.limiter.clear(client)
        _, cookie_value = store.create()
        engine.db.audit.record("owner:dashboard", "dashboard.login")
        response = redirect(f"{DASHBOARD_PREFIX}/")
        response.set_cookie(
            SESSION_COOKIE,
            cookie_value,
            httponly=True,
            samesite="strict",
            secure=secure(request),
            path=DASHBOARD_PREFIX,
            max_age=store.ttl_seconds,
        )
        response.delete_cookie(LOGIN_CSRF_COOKIE, path=DASHBOARD_PREFIX)
        return response

    @router.post("/logout")
    async def logout(request: Request) -> Response:
        session, _ = await post_session(request)
        store.destroy(session)
        engine.db.audit.record("owner:dashboard", "dashboard.logout")
        response = redirect(f"{DASHBOARD_PREFIX}/login")
        response.delete_cookie(SESSION_COOKIE, path=DASHBOARD_PREFIX)
        return response

    # ------------------------------------------------------------ approvals
    @router.get("/")
    async def approvals_page(request: Request) -> Response:
        session = page_session(request)
        pending = [views.approval_view(engine, a) for a in engine.pending_approvals()]
        return render(
            "approvals.html",
            request,
            session,
            nav="approvals",
            pending=pending,
            decided=views.recent_decisions(engine),
        )

    @router.get("/approvals/count")
    async def approvals_count(request: Request) -> Response:
        session = page_session(request)
        return render("_count.html", request, session, oob=False)

    async def _decide(request: Request, approval_id: int, decision: str) -> Response:
        session, form = await post_session(request)
        note = form.get("note", "").strip()[:500] or None
        error: str | None = None
        try:
            if decision == "reject":
                await engine.reject(approval_id, actor="owner:dashboard", note=note)
            else:
                edited = _edited_input(engine, approval_id, form) if decision == "edit" else None
                await engine.approve(
                    approval_id, actor="owner:dashboard", edited_input=edited, note=note
                )
        except (ApprovalError, ValueError) as exc:
            error = str(exc)
        approval = engine.db.approvals.get(approval_id)
        if approval is None:
            raise HTTPException(404, "no such approval")
        if not is_htmx(request):
            if error:
                pending = [views.approval_view(engine, a) for a in engine.pending_approvals()]
                return render(
                    "approvals.html",
                    request,
                    session,
                    status_code=400,
                    nav="approvals",
                    pending=pending,
                    decided=views.recent_decisions(engine),
                    page_error=error,
                )
            return redirect(f"{DASHBOARD_PREFIX}/")
        return render(
            "_approval_result.html",
            request,
            session,
            item=views.approval_view(engine, approval),
            error=error,
        )

    @router.post("/approvals/{approval_id}/approve")
    async def approve(request: Request, approval_id: int) -> Response:
        return await _decide(request, approval_id, "approve")

    @router.post("/approvals/{approval_id}/edit")
    async def edit_and_approve(request: Request, approval_id: int) -> Response:
        return await _decide(request, approval_id, "edit")

    @router.post("/approvals/{approval_id}/reject")
    async def reject(request: Request, approval_id: int) -> Response:
        return await _decide(request, approval_id, "reject")

    # -------------------------------------------------------- conversations
    @router.get("/conversations")
    async def conversations(request: Request) -> Response:
        session = page_session(request)
        return render(
            "conversations.html",
            request,
            session,
            nav="conversations",
            threads=views.thread_summaries(engine),
        )

    def _thread_context(thread_id: str) -> dict[str, Any]:
        channel = engine.db.threads.channel(thread_id)
        if channel is None:
            raise HTTPException(404, "conversation not found")
        row = engine.db.query_one("SELECT contact_id FROM threads WHERE id = ?", (thread_id,))
        contact = engine.db.contacts.get(row["contact_id"]) if row and row["contact_id"] else None
        pending = [a for a in engine.pending_approvals() if a.thread_id == thread_id]
        return {
            "thread_id": thread_id,
            "channel": channel,
            "contact": contact,
            "timeline": views.thread_timeline(engine, thread_id),
            "thread_pending": pending,
            "manual_ids": views.manual_message_ids(engine),
        }

    @router.get("/conversations/{thread_id:path}")
    async def thread(request: Request, thread_id: str) -> Response:
        session = page_session(request)
        return render(
            "thread.html", request, session, nav="conversations", **_thread_context(thread_id)
        )

    @router.post("/reply/{thread_id:path}")
    async def reply(request: Request, thread_id: str) -> Response:
        session, form = await post_session(request)
        ctx = _thread_context(thread_id)
        text = form.get("text", "").strip()
        notice: tuple[str, str] | None = None
        if not text:
            notice = ("error", "Type a message first.")
        elif len(text) > 2000:
            notice = ("error", "That message is too long (2000 characters max).")
        elif ctx["contact"] is None:
            notice = ("error", "This conversation has no customer to reply to.")
        else:
            contact = ctx["contact"]
            # Same rule as every delayed send: reactive only if the customer wrote within
            # compliance.reactive_window_minutes, otherwise proactive (quiet hours apply);
            # nothing reaches an opted-out customer.
            outcome = await engine.outbound.send(
                contact.to_contact(),
                text,
                channel=ctx["channel"],
                proactive="auto",
                thread_id=thread_id,
                workflow="owner",
            )
            engine.db.audit.record(
                "owner:dashboard",
                "message.manual",
                subject=f"contact:{contact.id}",
                outcome=outcome.status,
                reason=outcome.reason,
            )
            if outcome.message_id is not None:
                views.mark_manual(engine, outcome.message_id)
            notice = _send_notice(outcome.status, outcome.reason)
            ctx = _thread_context(thread_id)
        if not is_htmx(request):
            return render(
                "thread.html", request, session, nav="conversations", notice=notice, **ctx
            )
        return render("_thread_body.html", request, session, notice=notice, **ctx)

    # -------------------------------------------------------- runs & audit
    @router.get("/runs")
    async def runs(request: Request) -> Response:
        session = page_session(request)
        items = views.run_views(engine)
        return render(
            "runs.html",
            request,
            session,
            nav="activity",
            runs=items,
            total_cost=sum(v.run.cost_usd for v in items),
            total_tokens=sum(v.tokens for v in items),
        )

    @router.get("/audit")
    async def audit(request: Request, action: str = "", actor: str = "") -> Response:
        session = page_session(request)
        if action not in views.AUDIT_FILTERS:
            action = ""
        return render(
            "audit.html",
            request,
            session,
            nav="activity",
            entries=views.audit_entries(engine, action_prefix=action, actor=actor[:60]),
            filters=views.AUDIT_FILTERS,
            actors=views.audit_actors(engine),
            action=action,
            actor=actor,
        )

    # ----------------------------------------------------------- workflows
    @router.get("/workflows")
    async def workflows(request: Request) -> Response:
        session = page_session(request)
        return render(
            "workflows.html",
            request,
            session,
            nav="workflows",
            groups=views.workflow_views(engine),
        )

    @router.post("/workflows/{name}/toggle")
    async def toggle(request: Request, name: str) -> Response:
        session, form = await post_session(request)
        if name not in engine.workflows:
            raise HTTPException(404, "unknown workflow")
        engine.set_workflow_enabled(name, form.get("enabled") == "1", actor="owner:dashboard")
        if not is_htmx(request):
            return redirect(f"{DASHBOARD_PREFIX}/workflows")
        view = next(
            v
            for group in views.workflow_views(engine).values()
            for v in group
            if v.workflow.name == name
        )
        return render("_workflow.html", request, session, wf=view)

    # ----------------------------------------------------------- simulator
    def _sim_context(**extra: Any) -> dict[str, Any]:
        thread_id = f"simulator:{SIMULATOR_CONTACT.key}"
        return {
            "available": engine.connectors.has("simulator"),
            "messages": views.thread_messages(engine, thread_id, limit=60),
            "sim_name": SIMULATOR_CONTACT.name,
            "sim_phone": SIMULATOR_CONTACT.phone,
            **extra,
        }

    @router.get("/simulator")
    async def simulator(request: Request) -> Response:
        session = page_session(request)
        return render("simulator.html", request, session, nav="simulator", **_sim_context())

    @router.post("/simulator")
    async def simulator_send(request: Request) -> Response:
        session, form = await post_session(request)
        text = form.get("text", "").strip()[:2000]
        outcome: dict[str, Any] | None = None
        if text and engine.connectors.has("simulator"):
            simulator_connector = engine.connectors.get("simulator")
            assert isinstance(simulator_connector, SimulatorConnector)
            result = await engine.handle_event(
                Event(
                    channel="simulator",
                    contact=SIMULATOR_CONTACT,
                    text=text,
                    received_at=engine.clock.now(),
                )
            )
            outcome = {
                "workflow": views.workflow_label(engine, result.workflow)
                if result.workflow
                else None,
                "reason": result.route_reason,
                "status": result.status,
                "run_id": result.run_id,
                "approvals": len(result.approval_ids),
                "consent": result.consent,
            }
        ctx = _sim_context(outcome=outcome)
        if not is_htmx(request):
            return render("simulator.html", request, session, nav="simulator", **ctx)
        return render("_sim_chat.html", request, session, oob_count=True, **ctx)

    # ------------------------------------------------------------- settings
    @router.get("/settings")
    async def settings(request: Request) -> Response:
        session = page_session(request)
        profile = engine.profile
        days = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        hours = [(d.capitalize(), profile.hours.get(d) or []) for d in days]
        stores = [
            views.humanize(name)
            for name in ("calendar", "sheets")
            if engine.connectors.has_store(name)
        ]
        languages = {"en": "English", "hi": "Hindi", "hinglish": "Hinglish"}
        return render(
            "settings.html",
            request,
            session,
            nav="settings",
            profile=profile,
            hours=hours,
            compliance=engine.compliance,
            channels=[
                {
                    "label": views.channel_label(c.name),
                    "offline": isinstance(c, RecordingConnector),
                }
                for c in engine.connectors.connectors()
            ],
            languages=[languages.get(lang, lang) for lang in profile.languages],
            stores=stores,
            llm=engine.llm,
            provider=getattr(engine.provider, "name", type(engine.provider).__name__),
            packs=engine.packs,
        )

    return router


def _send_notice(status: str, reason: str | None) -> tuple[str, str]:
    if status == "sent":
        return ("ok", "Sent.")
    if status == "deferred":
        return ("warn", "It is quiet hours, so the message is queued and goes out in the morning.")
    if reason == "opted_out":
        return ("error", "Not sent: this customer has opted out of messages.")
    if reason == "rate_limited":
        return ("error", "Not sent: too many messages to this customer in the last hour.")
    return ("error", f"Not sent ({reason or status}).")


def _edited_input(engine: Engine, approval_id: int, form: dict[str, str]) -> dict[str, Any]:
    approval = engine.db.approvals.get(approval_id)
    if approval is None:
        raise ApprovalError(f"no approval #{approval_id}")
    proposed = approval.proposed_input
    edited = dict(proposed)
    raw_json = form.get("json_input", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"The advanced fields are not valid JSON: {exc.msg}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("The advanced fields must be a JSON object.")
        edited = parsed
    key = views.message_field(proposed)
    if key and "message" in form:
        message = form["message"].strip()
        if not message:
            raise ValueError("The message cannot be empty.")
        if message != str(proposed.get(key, "")).strip():
            edited[key] = message
    return edited
