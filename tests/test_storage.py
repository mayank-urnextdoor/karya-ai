from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from karya.clock import FakeClock
from karya.events import Contact
from karya.storage import Database


def test_contact_upsert_merges_fields(db: Database) -> None:
    first = db.contacts.upsert(Contact(phone="+911", name=None))
    second = db.contacts.upsert(Contact(phone="+911", name="Asha"))
    assert first.id == second.id
    assert second.name == "Asha"
    again = db.contacts.upsert(Contact(phone="+911"))
    assert again.name == "Asha"  # None does not erase known data


def test_opt_out_roundtrip(db: Database) -> None:
    contact = db.contacts.upsert(Contact(phone="+912"))
    db.optouts.opt_out(contact.id, keyword="STOP")
    assert db.optouts.is_opted_out(contact.id)
    assert db.contacts.get(contact.id).opted_out  # type: ignore[union-attr]
    db.optouts.opt_in(contact.id)
    assert not db.optouts.is_opted_out(contact.id)


def test_message_history_and_counts(db: Database, clock: FakeClock) -> None:
    contact = db.contacts.upsert(Contact(phone="+913"))
    for i in range(5):
        db.messages.add("t1", contact.id, "in" if i % 2 == 0 else "out", "whatsapp", f"m{i}")
        clock.advance(timedelta(minutes=1))
    db.messages.add("t1", contact.id, "out", "whatsapp", "failed one", status="failed")
    history = db.messages.history("t1", limit=3)
    assert [m.text for m in history] == ["m2", "m3", "m4"]
    assert db.messages.count_outbound_since(contact.id, clock.now() - timedelta(hours=1)) == 2


def test_approval_claim_is_exclusive(db: Database) -> None:
    approval = db.approvals.create(
        workflow="w",
        tool="notify",
        risk="send",
        proposed_input={"a": 1},
        summary="s",
        run_id=None,
        tool_call_id=None,
        contact_id=None,
        thread_id=None,
    )
    assert approval.status == "pending"
    assert db.approvals.claim(approval.id)
    assert not db.approvals.claim(approval.id)
    done = db.approvals.resolve(
        approval.id, "executed", decided_by="owner", final_input={"a": 2}, result={"ok": True}
    )
    assert done.edited and done.result == {"ok": True}
    assert db.approvals.list_all(status="pending") == []


def test_kv_namespaces_are_isolated(db: Database) -> None:
    a, b = db.kv("a"), db.kv("b")
    a.set("k", {"x": 1})
    assert a.get("k") == {"x": 1}
    assert b.get("k", "missing") == "missing"
    a.set("k2", 2)
    assert a.keys("k") == ["k", "k2"]
    a.delete("k")
    assert a.get("k") is None


def test_outbox_due(db: Database, clock: FakeClock) -> None:
    contact = db.contacts.upsert(Contact(phone="+914"))
    item = db.outbox.enqueue(
        contact.id,
        "whatsapp",
        "hi",
        clock.now() + timedelta(hours=2),
        reason="quiet_hours",
        workflow=None,
    )
    assert db.outbox.due(clock.now()) == []
    clock.advance(timedelta(hours=2))
    assert [i.id for i in db.outbox.due(clock.now())] == [item.id]
    db.outbox.mark(item.id, "sent")
    assert db.outbox.due(clock.now()) == []


def test_runs_accumulate_usage(db: Database) -> None:
    run_id = db.runs.start("w", thread_id=None, contact_id=None, event_id=None, model="m")
    for _ in range(2):
        db.runs.add_usage(
            run_id,
            input_tokens=100,
            output_tokens=10,
            cache_read_tokens=5,
            cache_write_tokens=0,
            cost_usd=0.5,
        )
    db.runs.add_step(run_id, "llm", "m", {"x": 1})
    db.runs.finish(run_id, "completed", stop_reason="end_turn")
    run = db.runs.get(run_id)
    assert run is not None
    assert (run.steps, run.input_tokens, run.output_tokens, run.cost_usd) == (2, 200, 20, 1.0)
    assert run.status == "completed" and run.finished_at is not None
    assert [s.kind for s in db.runs.steps(run_id)] == ["llm"]


def test_file_database_persists(tmp_path: Path, clock: FakeClock) -> None:
    path = tmp_path / "k.db"
    first = Database(path, clock=clock)
    first.audit.record("owner", "x.y", subject="s", detail=1)
    first.close()
    second = Database(path, clock=clock)
    entries = second.audit.list_all()
    assert [(e.actor, e.action, e.details) for e in entries] == [("owner", "x.y", {"detail": 1})]
    second.close()
