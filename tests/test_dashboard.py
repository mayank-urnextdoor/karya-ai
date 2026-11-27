from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from conftest import CUSTOMER, START, EngineFactory, message, sent_texts
from karya.app import create_app
from karya.bootstrap import build_engine, default_registry
from karya.clock import FakeClock
from karya.connectors.base import ConnectorRegistry
from karya.engine import Engine
from karya.llm.scripted import ScriptedProvider
from karya.pack import get_pack
from karya.profile import load_config
from karya.storage import Database

TOKEN = "dashboard-test-token-0123456789"
HX = {"HX-Request": "true"}
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def login(client: TestClient, token: str = TOKEN) -> str:
    """Sign in through the real form; returns the session's CSRF token."""
    page = client.get("/dashboard/login")
    match = CSRF_RE.search(page.text)
    assert match, page.text
    response = client.post(
        "/dashboard/login",
        data={"csrf_token": match.group(1), "token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    home = client.get("/dashboard/")
    assert home.status_code == 200
    found = CSRF_RE.search(home.text)
    assert found
    return found.group(1)


@pytest.fixture
def engine(make_engine: EngineFactory) -> Engine:
    return make_engine()


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    with TestClient(create_app(engine, admin_token=TOKEN)) as test_client:
        yield test_client


async def _pending_notify(engine: Engine, provider: ScriptedProvider, clock: FakeClock) -> int:
    provider.queue(
        {"tool_calls": [{"name": "notify", "input": {"phone": "+919000000555", "text": "hi"}}]},
        {"text": "The team will confirm."},
    )
    result = await engine.handle_event(message("help with my order", clock))
    (approval_id,) = result.approval_ids
    return approval_id


# ------------------------------------------------------------------------ auth
def test_without_token_dashboard_shows_setup_and_refuses(make_engine: EngineFactory) -> None:
    with TestClient(create_app(make_engine(), admin_token=None)) as client:
        page = client.get("/dashboard/login")
        assert page.status_code == 503
        assert "KARYA_ADMIN_TOKEN" in page.text and "Set an access token" in page.text
        assert client.get("/dashboard/").url.path == "/dashboard/login"
        posted = client.post("/dashboard/login", data={"token": "", "csrf_token": "x"})
        assert posted.status_code == 503
        assert "karya_session" not in posted.cookies


def test_root_redirects_and_login_page_sets_hardened_csrf_cookie(client: TestClient) -> None:
    assert client.app.state.dashboard_path == "/dashboard"  # type: ignore[attr-defined]
    assert client.get("/", follow_redirects=False).headers["location"] == "/dashboard/"
    page = client.get("/dashboard/login")
    cookie = page.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/dashboard" in cookie
    assert "Content-Security-Policy" in page.headers
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]


def test_wrong_token_is_rejected_and_audited(client: TestClient, engine: Engine) -> None:
    page = client.get("/dashboard/login")
    csrf = CSRF_RE.search(page.text).group(1)  # type: ignore[union-attr]
    response = client.post("/dashboard/login", data={"csrf_token": csrf, "token": "nope"})
    assert response.status_code == 401
    assert "not right" in response.text
    assert "karya_session" not in client.cookies
    assert client.get("/dashboard/", follow_redirects=False).status_code == 303
    actions = [e.action for e in engine.db.audit.list_all()]
    assert "dashboard.login_failed" in actions


def test_login_form_needs_its_csrf_cookie(client: TestClient) -> None:
    # A cross-site form post has no login CSRF cookie to match.
    response = client.post("/dashboard/login", data={"csrf_token": "forged", "token": TOKEN})
    assert response.status_code == 403
    assert "karya_session" not in response.cookies


def test_failed_logins_are_throttled(client: TestClient) -> None:
    for _ in range(5):
        csrf = CSRF_RE.search(client.get("/dashboard/login").text).group(1)  # type: ignore[union-attr]
        client.post("/dashboard/login", data={"csrf_token": csrf, "token": "wrong"})
    csrf = CSRF_RE.search(client.get("/dashboard/login").text).group(1)  # type: ignore[union-attr]
    response = client.post("/dashboard/login", data={"csrf_token": csrf, "token": TOKEN})
    assert response.status_code == 429


def test_session_cookie_is_signed_httponly_and_strict(client: TestClient) -> None:
    page = client.get("/dashboard/login")
    csrf = CSRF_RE.search(page.text).group(1)  # type: ignore[union-attr]
    response = client.post(
        "/dashboard/login", data={"csrf_token": csrf, "token": TOKEN}, follow_redirects=False
    )
    header = response.headers["set-cookie"]
    assert "karya_session=" in header
    assert "HttpOnly" in header and "SameSite=strict" in header and "Path=/dashboard" in header
    value = client.cookies["karya_session"]
    assert TOKEN not in value
    for path in ("/dashboard/", "/dashboard/settings", "/dashboard/workflows"):
        page = client.get(path)
        assert page.status_code == 200
        assert TOKEN not in page.text  # the admin token never reaches a template
    # Tampering with the signature drops the session.
    client.cookies.clear()
    client.cookies.set("karya_session", value[:-2] + "00")
    assert client.get("/dashboard/", follow_redirects=False).status_code == 303


def test_logout_needs_csrf_and_ends_the_session(client: TestClient) -> None:
    csrf = login(client)
    assert client.post("/dashboard/logout", data={}).status_code == 403
    assert client.get("/dashboard/").status_code == 200
    response = client.post("/dashboard/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303
    assert client.get("/dashboard/", follow_redirects=False).status_code == 303


async def test_posts_without_valid_csrf_change_nothing(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    approval_id = await _pending_notify(engine, provider, clock)
    csrf = login(client)
    url = f"/dashboard/approvals/{approval_id}/approve"
    assert client.post(url, data={}).status_code == 403
    assert client.post(url, data={"csrf_token": "wrong"}).status_code == 403
    cross_site = client.post(
        url, data={"csrf_token": csrf}, headers={"Origin": "https://evil.example"}
    )
    assert cross_site.status_code == 403
    assert client.post(url, json={"csrf_token": csrf}).status_code == 415
    assert engine.db.approvals.get(approval_id).status == "pending"  # type: ignore[union-attr]
    assert "hi" not in sent_texts(engine.connectors)  # the proposed message was not sent
    assert "dashboard.csrf_rejected" in [e.action for e in engine.db.audit.list_all()]


def test_post_without_session_is_unauthorised(client: TestClient) -> None:
    response = client.post("/dashboard/approvals/1/approve", data={}, headers=HX)
    assert response.status_code == 401
    assert response.headers["HX-Redirect"] == "/dashboard/login"


# ------------------------------------------------------------------- approvals
async def test_approve_executes_the_tool(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    approval_id = await _pending_notify(engine, provider, clock)
    csrf = login(client)
    page = client.get("/dashboard/")
    assert "Send to Priya" not in page.text  # summary rendered readably, not as JSON
    assert "help with my order" in page.text  # what the customer wrote
    assert 'id="approval-count"' in page.text and ">1</span>" in page.text

    response = client.post(
        f"/dashboard/approvals/{approval_id}/approve", data={"csrf_token": csrf}, headers=HX
    )
    assert response.status_code == 200
    assert "Approved" in response.text and 'hx-swap-oob="true"' in response.text
    decided = engine.db.approvals.get(approval_id)
    assert decided is not None and decided.status == "executed" and not decided.edited
    assert decided.decided_by == "owner:dashboard"
    assert sent_texts(engine.connectors)[-1] == "hi"


async def test_edit_then_approve_sends_the_owner_text(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    approval_id = await _pending_notify(engine, provider, clock)
    csrf = login(client)
    original_json = engine.db.approvals.get(approval_id).proposed_input  # type: ignore[union-attr]
    import json

    response = client.post(
        f"/dashboard/approvals/{approval_id}/edit",
        data={
            "csrf_token": csrf,
            "message": "Your order ships today.",
            "json_input": json.dumps(original_json, indent=2),
            "note": "softened",
        },
        headers=HX,
    )
    assert response.status_code == 200 and "with your changes" in response.text
    decided = engine.db.approvals.get(approval_id)
    assert decided is not None and decided.status == "executed" and decided.edited
    assert decided.final_input == {"phone": "+919000000555", "text": "Your order ships today."}
    assert decided.note == "softened"
    assert sent_texts(engine.connectors)[-1] == "Your order ships today."


async def test_advanced_json_edit_and_invalid_json(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    approval_id = await _pending_notify(engine, provider, clock)
    csrf = login(client)
    url = f"/dashboard/approvals/{approval_id}/edit"
    bad = client.post(url, data={"csrf_token": csrf, "json_input": "{not json"}, headers=HX)
    assert "not valid JSON" in bad.text
    invalid = client.post(
        url, data={"csrf_token": csrf, "json_input": '{"text": "no phone"}'}, headers=HX
    )
    assert "edited input is invalid" in invalid.text
    assert engine.db.approvals.get(approval_id).status == "pending"  # type: ignore[union-attr]

    good = client.post(
        url,
        data={"csrf_token": csrf, "json_input": '{"phone": "+919000000777", "text": "hi"}'},
        headers=HX,
    )
    assert "Approved" in good.text
    decided = engine.db.approvals.get(approval_id)
    assert decided is not None and decided.final_input == {"phone": "+919000000777", "text": "hi"}
    last = engine.connectors.get("whatsapp").sent[-1]  # type: ignore[attr-defined]
    assert last.contact.phone == "+919000000777"


async def test_reject_discards_the_tool_call(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    approval_id = await _pending_notify(engine, provider, clock)
    csrf = login(client)
    before = sent_texts(engine.connectors)
    response = client.post(
        f"/dashboard/approvals/{approval_id}/reject",
        data={"csrf_token": csrf, "note": "not now"},
        headers=HX,
    )
    assert "Rejected" in response.text and "Nothing was sent" in response.text
    decided = engine.db.approvals.get(approval_id)
    assert decided is not None and decided.status == "rejected" and decided.note == "not now"
    assert sent_texts(engine.connectors) == before
    # A decision is single-use.
    again = client.post(
        f"/dashboard/approvals/{approval_id}/approve", data={"csrf_token": csrf}, headers=HX
    )
    assert "already rejected" in again.text


async def test_decisions_work_without_htmx(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    approval_id = await _pending_notify(engine, provider, clock)
    csrf = login(client)
    response = client.post(
        f"/dashboard/approvals/{approval_id}/approve",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"] == "/dashboard/"
    assert engine.db.approvals.get(approval_id).status == "executed"  # type: ignore[union-attr]


async def test_escalation_card_and_customer_text_is_escaped(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    provider.queue(
        {
            "tool_calls": [
                {
                    "name": "escalate_to_owner",
                    "input": {
                        "category": "medical",
                        "summary": "Asks about a rash",
                        "draft_reply": "The doctor will reply here.",
                    },
                }
            ]
        },
        {"text": "I have told the doctor."},
    )
    await engine.handle_event(message("help <script>alert(1)</script>", clock))
    login(client)
    page = client.get("/dashboard/").text
    assert "Medical question from Priya" in page
    assert "The doctor will reply here." in page and "Asks about a rash" in page
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


# ------------------------------------------------------------------- workflows
async def test_workflow_toggle_is_persisted_and_respected_by_routing(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    csrf = login(client)
    response = client.post(
        "/dashboard/workflows/testpack.support/toggle",
        data={"csrf_token": csrf, "enabled": "0"},
        headers=HX,
    )
    assert response.status_code == 200 and 'aria-checked="false"' in response.text
    assert not engine.is_workflow_enabled("testpack.support")

    provider.queue({"text": "general answer"})
    result = await engine.handle_event(message("help", clock))
    assert result.workflow == "testpack.faq"  # support is off: falls through to the default

    client.post(
        "/dashboard/workflows/testpack.support/toggle",
        data={"csrf_token": csrf, "enabled": "1"},
        headers=HX,
    )
    provider.queue({"text": "support answer"})
    result = await engine.handle_event(message("help", clock))
    assert result.workflow == "testpack.support"
    actions = [e.action for e in engine.db.audit.list_all(action_prefix="workflow.")]
    assert actions == ["workflow.disabled", "workflow.enabled"]
    assert (
        client.post(
            "/dashboard/workflows/nope/toggle", data={"csrf_token": csrf, "enabled": "0"}
        ).status_code
        == 404
    )


# --------------------------------------------------------------- conversations
async def test_manual_reply_goes_through_gateway_and_respects_opt_out(
    client: TestClient,
    engine: Engine,
    registry: ConnectorRegistry,
    provider: ScriptedProvider,
    clock: FakeClock,
) -> None:
    provider.queue({"text": "We open at 10."})
    await engine.handle_event(message("timings?", clock))
    thread = f"whatsapp:{CUSTOMER.key}"
    csrf = login(client)

    listing = client.get("/dashboard/conversations").text
    assert "Priya" in listing and "We open at 10." in listing

    url = "/dashboard/reply/whatsapp%3Aphone%3A%2B919000000101"
    sent = client.post(url, data={"csrf_token": csrf, "text": "See you soon!"}, headers=HX)
    assert sent.status_code == 200 and "Sent." in sent.text
    assert sent_texts(registry)[-1] == "See you soon!"
    view = client.get(f"/dashboard/conversations/{thread}").text
    assert "See you soon!" in view and "You, " in view

    await engine.handle_event(message("STOP", clock))
    assert "Opted out" in client.get("/dashboard/conversations").text
    before = len(sent_texts(registry))
    blocked = client.post(url, data={"csrf_token": csrf, "text": "Come back!"}, headers=HX)
    assert "opted out" in blocked.text
    assert len(sent_texts(registry)) == before
    actions = [e.action for e in engine.db.audit.list_all()]
    assert "message.blocked" in actions and "message.manual" in actions


async def test_thread_shows_agent_steps_collapsed(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    provider.queue(
        {"tool_calls": [{"name": "lookup", "input": {"text": "order 7"}}]},
        {"text": "Order 7 is packed."},
    )
    await engine.handle_event(message("help with order 7", clock))
    login(client)
    page = client.get(f"/dashboard/conversations/whatsapp:{CUSTOMER.key}").text
    assert "<details" in page and "Assistant steps for this reply" in page
    assert "Lookup: done" in page and "Order 7 is packed." in page
    assert client.get("/dashboard/conversations/whatsapp:nobody").status_code == 404


# ---------------------------------------------------------------- runs & audit
async def test_runs_and_audit_pages(
    client: TestClient, engine: Engine, provider: ScriptedProvider, clock: FakeClock
) -> None:
    approval_id = await _pending_notify(engine, provider, clock)
    await engine.reject(approval_id, note="x")
    login(client)
    runs = client.get("/dashboard/runs").text
    assert "General support" in runs and "Est. cost" in runs
    audit = client.get("/dashboard/audit", params={"action": "approval."}).text
    assert "approval.rejected" in audit and "message.sent" not in audit
    everything = client.get("/dashboard/audit", params={"action": "bogus"}).text
    assert "message.sent" in everything


# ------------------------------------------------------------------- simulator
@pytest.fixture
def clinic_engine() -> Engine:
    pack = get_pack("clinic")
    clock = FakeClock(START)
    return build_engine(
        load_config(pack.profile_template),
        base_dir=pack.root,
        provider=ScriptedProvider(),
        clock=clock,
        db=Database(":memory:", clock=clock),
        connectors=default_registry(clock),
    )


def test_simulator_round_trip_with_clinic_pack(clinic_engine: Engine) -> None:
    provider = clinic_engine.provider
    assert isinstance(provider, ScriptedProvider)
    provider.queue(
        {"tool_calls": [{"name": "find_free_slots", "input": {"day": "2026-12-08"}}]},
        {"text": "Tomorrow 10:00 and 10:20 are free. Which suits you?"},
    )
    with TestClient(create_app(clinic_engine, admin_token=TOKEN)) as client:
        csrf = login(client)
        assert "Say hello" in client.get("/dashboard/simulator").text
        response = client.post(
            "/dashboard/simulator",
            data={"csrf_token": csrf, "text": "Can I book an appointment tomorrow?"},
            headers=HX,
        )
        assert response.status_code == 200
        assert "Tomorrow 10:00 and 10:20 are free" in response.text
        assert "Book, reschedule or cancel appointments" in response.text
        simulator = clinic_engine.connectors.get("simulator")
        assert [s.message.text for s in simulator.sent] == [  # type: ignore[attr-defined]
            "Tomorrow 10:00 and 10:20 are free. Which suits you?"
        ]
        steps = clinic_engine.db.runs.steps(clinic_engine.db.runs.list_all()[0].id)
        assert any(s.name == "find_free_slots" and s.payload["status"] == "ok" for s in steps)
        assert provider.remaining == 0


def test_settings_and_workflows_pages_describe_the_pack(clinic_engine: Engine) -> None:
    with TestClient(create_app(clinic_engine, admin_token=TOKEN)) as client:
        login(client)
        settings = client.get("/dashboard/settings").text
        assert "Sharma Family Clinic" in settings and "21:00 to 09:00" in settings
        assert "WhatsApp" in settings and "offline test" in settings
        workflows = client.get("/dashboard/workflows").text
        assert "Every day at 18:00" in workflows and "FAQ" in workflows
        assert "appointment.completed" in workflows


def test_demo_seed_renders_every_page() -> None:
    from karya.dashboard.demo import build_demo, seed

    app, engine, clock, provider = build_demo(TOKEN)
    with TestClient(app) as client:
        client.portal.call(seed, engine, clock, provider)
        clock.go_live()
        login(client)
        assert len(engine.pending_approvals()) == 3
        for path in (
            "/dashboard/",
            "/dashboard/conversations",
            "/dashboard/runs",
            "/dashboard/audit",
            "/dashboard/workflows",
            "/dashboard/simulator",
            "/dashboard/settings",
            "/dashboard/approvals/count",
        ):
            assert client.get(path).status_code == 200, path
        for thread in engine.db.query("SELECT id FROM threads"):
            assert client.get(f"/dashboard/conversations/{thread['id']}").status_code == 200


def test_dashboard_can_be_left_out(make_engine: EngineFactory) -> None:
    with TestClient(create_app(make_engine(), admin_token=TOKEN, dashboard=False)) as client:
        assert client.get("/dashboard/login").status_code == 404
        assert getattr(client.app.state, "dashboard_path", None) is None  # type: ignore[attr-defined]
        assert client.get("/health").status_code == 200


def test_non_ascii_cookies_and_csrf_are_rejected_not_500(client: TestClient) -> None:
    from karya.dashboard.auth import LOGIN_CSRF_COOKIE, SESSION_COOKIE

    # forged session cookie with a non-ASCII signature
    client.cookies.clear()
    page = client.get("/dashboard/", headers={"Cookie": f"{SESSION_COOKIE}=abc.é".encode()})
    assert page.status_code == 200 and page.url.path == "/dashboard/login"

    # login form: non-ASCII double-submit cookie
    client.cookies.clear()
    form = {"csrf_token": "x", "token": TOKEN}
    cookie = {"Cookie": f"{LOGIN_CSRF_COOKIE}=é".encode()}
    response = client.post("/dashboard/login", data=form, headers=cookie)
    assert response.status_code == 403

    # signed in: non-ASCII CSRF header on a POST
    csrf = login(client)
    assert csrf
    denied = client.post("/dashboard/logout", headers={"X-CSRF-Token": "é".encode()})
    assert denied.status_code == 403
