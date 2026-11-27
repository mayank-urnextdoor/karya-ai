from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from conftest import EngineFactory
from karya.app import create_app
from karya.cli import app as cli_app
from karya.llm.scripted import ScriptedProvider

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_health_is_public_and_admin_needs_token(make_engine: EngineFactory) -> None:
    with TestClient(create_app(make_engine(), admin_token=TOKEN)) as client:
        health = client.get("/health").json()
        assert health["status"] == "ok" and "testpack.support" in health["workflows"]
        assert client.get("/approvals").status_code == 401
        assert client.get("/approvals", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert client.get("/approvals", headers=AUTH).json() == []


def test_admin_disabled_without_token(make_engine: EngineFactory) -> None:
    with TestClient(create_app(make_engine(), admin_token=None)) as client:
        assert client.get("/approvals", headers=AUTH).status_code == 503


def test_simulator_message_and_approval_over_http(
    make_engine: EngineFactory, provider: ScriptedProvider
) -> None:
    provider.queue(
        {"tool_calls": [{"name": "notify", "input": {"phone": "+919000000555", "text": "hi"}}]},
        {"text": "The team will confirm."},
    )
    with TestClient(create_app(make_engine(), admin_token=TOKEN)) as client:
        reply = client.post(
            "/simulator/messages", headers=AUTH, json={"text": "help", "phone": "+919000000101"}
        ).json()
        assert reply["replies"] == ["The team will confirm."]
        (approval_id,) = reply["approval_ids"]
        pending = client.get("/approvals", headers=AUTH).json()
        assert [a["id"] for a in pending] == [approval_id]
        edited = {"phone": "+919000000555", "text": "edited"}
        decided = client.post(
            f"/approvals/{approval_id}/approve", headers=AUTH, json={"edited_input": edited}
        ).json()
        assert decided["status"] == "executed" and decided["final_input"] == edited
        again = client.post(f"/approvals/{approval_id}/reject", headers=AUTH, json={})
        assert again.status_code == 409
        runs = client.get("/runs", headers=AUTH).json()
        assert runs[0]["workflow"] == "testpack.support" and runs[0]["transcript"] == []


def test_domain_event_over_http(make_engine: EngineFactory) -> None:
    with TestClient(create_app(make_engine(), admin_token=TOKEN)) as client:
        body = client.post("/events", headers=AUTH, json={"type": "order.completed"}).json()
        assert body["workflow"] == "testpack.followup"
        assert len(body["approval_ids"]) == 1  # default policy: send needs approval


runner = CliRunner()


def test_cli_packs_list() -> None:
    result = runner.invoke(cli_app, ["packs", "list"])
    assert result.exit_code == 0 and "clinic" in result.output


def test_cli_init_writes_profile_and_data(tmp_path: Path) -> None:
    result = runner.invoke(cli_app, ["init", "--pack", "clinic", "--dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "karya.yaml").exists() and (tmp_path / "data" / "appointments.csv").exists()
    again = runner.invoke(cli_app, ["init", "--pack", "clinic", "--dir", str(tmp_path)])
    assert again.exit_code == 1


def test_cli_unknown_pack() -> None:
    result = runner.invoke(cli_app, ["init", "--pack", "bakery"])
    assert result.exit_code == 2 and "unknown pack" in result.output


def test_cli_simulate_offline_replays_demo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    result = runner.invoke(cli_app, ["simulate", "--pack", "clinic", "--script", "hinglish"])
    assert result.exit_code == 0, result.output
    assert "consent: opt_out" in result.output


def test_cli_approvals_with_file_db(tmp_path: Path) -> None:
    runner.invoke(cli_app, ["init", "--pack", "clinic", "--dir", str(tmp_path)])
    config = tmp_path / "karya.yaml"
    listed = runner.invoke(cli_app, ["approvals", "list", "--config", str(config)])
    assert listed.exit_code == 0, listed.output
    missing = runner.invoke(cli_app, ["approvals", "reject", "1", "--config", str(config)])
    assert missing.exit_code == 1 and "no approval #1" in missing.output


def test_non_ascii_bearer_token_is_401_not_500(make_engine: EngineFactory) -> None:
    with TestClient(create_app(make_engine(), admin_token=TOKEN)) as client:
        bad = {"Authorization": "Bearer tökén".encode()}
        assert client.get("/approvals", headers=bad).status_code == 401
