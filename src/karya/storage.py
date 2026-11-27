"""SQLite persistence with a small repository-style API.

``Database`` owns one connection and exposes one repository per concern::

    db = Database("karya.db", clock=SystemClock())
    contact = db.contacts.upsert(Contact(phone="+919800000001", name="Priya"))
    db.messages.add(thread_id, contact.id, "in", "whatsapp", "hi")
    db.audit.record("owner", "approval.approve", subject="approval:3")

Design notes:

* Plain :mod:`sqlite3`, no ORM: the schema is small and the queries are simple.
* Calls are synchronous. They are short local transactions, so they are invoked directly
  from async code; a networked database would sit behind the same repository methods.
* Timestamps are stored as ISO-8601 UTC strings and come from the injected clock, so
  tests with a :class:`~karya.clock.FakeClock` are fully deterministic.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from karya.clock import Clock, SystemClock, ensure_aware
from karya.events import Contact
from karya.models import (
    Approval,
    ApprovalStatus,
    AuditEntry,
    ContactRecord,
    Direction,
    MessageRecord,
    OutboxItem,
    Risk,
    RunRecord,
    RunStatus,
    RunStep,
)

__all__ = ["SCHEMA_VERSION", "Database", "KVStore"]

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    name TEXT, phone TEXT, email TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS opt_outs (
    contact_id INTEGER PRIMARY KEY REFERENCES contacts(id),
    opted_out_at TEXT NOT NULL,
    keyword TEXT
);
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    contact_id INTEGER REFERENCES contacts(id),
    channel TEXT NOT NULL,
    last_workflow TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL,
    contact_id INTEGER REFERENCES contacts(id),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    channel TEXT NOT NULL,
    text TEXT NOT NULL,
    run_id INTEGER,
    status TEXT NOT NULL DEFAULT 'sent',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_thread ON messages(thread_id, id);
CREATE INDEX IF NOT EXISTS ix_messages_contact ON messages(contact_id, direction, created_at);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    workflow TEXT NOT NULL,
    thread_id TEXT, contact_id INTEGER, event_id TEXT,
    status TEXT NOT NULL,
    model TEXT, stop_reason TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL, finished_at TEXT,
    error TEXT,
    transcript TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS run_steps (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    idx INTEGER NOT NULL,
    kind TEXT NOT NULL, name TEXT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    workflow TEXT NOT NULL, tool TEXT NOT NULL, risk TEXT NOT NULL,
    proposed_input TEXT NOT NULL, final_input TEXT,
    summary TEXT NOT NULL,
    run_id INTEGER, tool_call_id TEXT, contact_id INTEGER, thread_id TEXT,
    created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT, note TEXT,
    result TEXT
);
CREATE INDEX IF NOT EXISTS ix_approvals_status ON approvals(status, id);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    subject TEXT, details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    namespace TEXT NOT NULL, key TEXT NOT NULL,
    value TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, key)
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    channel TEXT NOT NULL, text TEXT NOT NULL,
    not_before TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT, workflow TEXT,
    created_at TEXT NOT NULL,
    message_type TEXT
);
CREATE TABLE IF NOT EXISTS schedule_state (
    workflow TEXT PRIMARY KEY,
    last_fired_at TEXT NOT NULL
);
"""


def _ts(value: datetime) -> str:
    return ensure_aware(value).isoformat()


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _dt_required(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


class _Repo:
    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _now(self) -> str:
        return _ts(self._db.clock.now())


class ContactRepo(_Repo):
    def upsert(self, contact: Contact) -> ContactRecord:
        """Insert or update a contact keyed by :attr:`Contact.key`; returns the record."""
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO contacts (key, name, phone, email, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                     name = COALESCE(excluded.name, contacts.name),
                     phone = COALESCE(excluded.phone, contacts.phone),
                     email = COALESCE(excluded.email, contacts.email)""",
                (contact.key, contact.name, contact.phone, contact.email, self._now),
            )
        record = self.by_key(contact.key)
        assert record is not None
        return record

    def by_key(self, key: str) -> ContactRecord | None:
        row = self._db.query_one(
            """SELECT c.*, o.contact_id IS NOT NULL AS opted_out FROM contacts c
               LEFT JOIN opt_outs o ON o.contact_id = c.id WHERE c.key = ?""",
            (key,),
        )
        return self._from_row(row) if row else None

    def get(self, contact_id: int) -> ContactRecord | None:
        row = self._db.query_one(
            """SELECT c.*, o.contact_id IS NOT NULL AS opted_out FROM contacts c
               LEFT JOIN opt_outs o ON o.contact_id = c.id WHERE c.id = ?""",
            (contact_id,),
        )
        return self._from_row(row) if row else None

    def list_all(self) -> list[ContactRecord]:
        rows = self._db.query(
            """SELECT c.*, o.contact_id IS NOT NULL AS opted_out FROM contacts c
               LEFT JOIN opt_outs o ON o.contact_id = c.id ORDER BY c.id"""
        )
        return [self._from_row(r) for r in rows]

    @staticmethod
    def _from_row(row: sqlite3.Row) -> ContactRecord:
        return ContactRecord(
            id=row["id"],
            key=row["key"],
            name=row["name"],
            phone=row["phone"],
            email=row["email"],
            created_at=_dt_required(row["created_at"]),
            opted_out=bool(row["opted_out"]),
        )


class OptOutRepo(_Repo):
    def opt_out(self, contact_id: int, keyword: str | None = None) -> None:
        with self._db.tx() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO opt_outs (contact_id, opted_out_at, keyword) VALUES (?,?,?)",
                (contact_id, self._now, keyword),
            )

    def opt_in(self, contact_id: int) -> None:
        with self._db.tx() as cur:
            cur.execute("DELETE FROM opt_outs WHERE contact_id = ?", (contact_id,))

    def is_opted_out(self, contact_id: int) -> bool:
        return (
            self._db.query_one("SELECT 1 FROM opt_outs WHERE contact_id = ?", (contact_id,))
            is not None
        )


class ThreadRepo(_Repo):
    def touch(self, thread_id: str, contact_id: int | None, channel: str) -> None:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO threads (id, contact_id, channel, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at""",
                (thread_id, contact_id, channel, self._now, self._now),
            )

    def set_last_workflow(self, thread_id: str, workflow: str) -> None:
        with self._db.tx() as cur:
            cur.execute(
                "UPDATE threads SET last_workflow = ?, updated_at = ? WHERE id = ?",
                (workflow, self._now, thread_id),
            )

    def channel(self, thread_id: str) -> str | None:
        row = self._db.query_one("SELECT channel FROM threads WHERE id = ?", (thread_id,))
        return str(row["channel"]) if row else None

    def last_workflow(self, thread_id: str) -> tuple[str, datetime] | None:
        row = self._db.query_one(
            "SELECT last_workflow, updated_at FROM threads WHERE id = ?", (thread_id,)
        )
        if row is None or row["last_workflow"] is None:
            return None
        return row["last_workflow"], _dt_required(row["updated_at"])


class MessageRepo(_Repo):
    def add(
        self,
        thread_id: str,
        contact_id: int | None,
        direction: Direction,
        channel: str,
        text: str,
        *,
        run_id: int | None = None,
        status: str = "sent",
    ) -> MessageRecord:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO messages
                   (thread_id, contact_id, direction, channel, text, run_id, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (thread_id, contact_id, direction, channel, text, run_id, status, self._now),
            )
            message_id = cur.lastrowid
        assert message_id is not None
        row = self._db.query_one("SELECT * FROM messages WHERE id = ?", (message_id,))
        assert row is not None
        return self._from_row(row)

    def history(
        self, thread_id: str, limit: int = 20, *, contact_id: int | None = None
    ) -> list[MessageRecord]:
        """Most recent ``limit`` delivered messages of a thread, oldest first.

        With ``contact_id``, only messages from or to that contact are returned.
        """
        if contact_id is None:
            rows = self._db.query(
                """SELECT * FROM (SELECT * FROM messages WHERE thread_id = ? AND status = 'sent'
                   ORDER BY id DESC LIMIT ?) ORDER BY id""",
                (thread_id, limit),
            )
        else:
            rows = self._db.query(
                """SELECT * FROM (SELECT * FROM messages WHERE thread_id = ? AND status = 'sent'
                   AND contact_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id""",
                (thread_id, contact_id, limit),
            )
        return [self._from_row(r) for r in rows]

    def last_inbound_at(self, contact_id: int) -> datetime | None:
        """When ``contact_id`` last sent us a message (any thread, any channel)."""
        row = self._db.query_one(
            """SELECT created_at FROM messages WHERE contact_id = ? AND direction = 'in'
               ORDER BY id DESC LIMIT 1""",
            (contact_id,),
        )
        return _dt(row["created_at"]) if row else None

    def count_outbound_since(self, contact_id: int, since: datetime) -> int:
        row = self._db.query_one(
            """SELECT COUNT(*) AS n FROM messages WHERE contact_id = ? AND direction = 'out'
               AND status = 'sent' AND created_at >= ?""",
            (contact_id, _ts(since)),
        )
        return int(row["n"]) if row else 0

    @staticmethod
    def _from_row(row: sqlite3.Row) -> MessageRecord:
        return MessageRecord(
            id=row["id"],
            thread_id=row["thread_id"],
            contact_id=row["contact_id"],
            direction=row["direction"],
            channel=row["channel"],
            text=row["text"],
            created_at=_dt_required(row["created_at"]),
            run_id=row["run_id"],
            status=row["status"],
        )


class RunRepo(_Repo):
    def start(
        self,
        workflow: str,
        *,
        thread_id: str | None,
        contact_id: int | None,
        event_id: str | None,
        model: str | None,
    ) -> int:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO runs (workflow, thread_id, contact_id, event_id, status, model,
                   started_at) VALUES (?, ?, ?, ?, 'running', ?, ?)""",
                (workflow, thread_id, contact_id, event_id, model, self._now),
            )
            run_id = cur.lastrowid
        assert run_id is not None
        return run_id

    def count_for_contact_since(self, contact_id: int, since: datetime) -> int:
        row = self._db.query_one(
            "SELECT COUNT(*) AS n FROM runs WHERE contact_id = ? AND started_at >= ?",
            (contact_id, _ts(since)),
        )
        return int(row["n"]) if row else 0

    def add_step(self, run_id: int, kind: str, name: str | None, payload: dict[str, Any]) -> None:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO run_steps (run_id, idx, kind, name, payload, created_at)
                   VALUES (?, (SELECT COUNT(*) FROM run_steps WHERE run_id = ?), ?, ?, ?, ?)""",
                (run_id, run_id, kind, name, _dumps(payload), self._now),
            )

    def add_usage(
        self,
        run_id: int,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int,
        cache_write_tokens: int,
        cost_usd: float,
    ) -> None:
        with self._db.tx() as cur:
            cur.execute(
                """UPDATE runs SET steps = steps + 1,
                     input_tokens = input_tokens + ?, output_tokens = output_tokens + ?,
                     cache_read_tokens = cache_read_tokens + ?,
                     cache_write_tokens = cache_write_tokens + ?,
                     cost_usd = cost_usd + ? WHERE id = ?""",
                (
                    input_tokens,
                    output_tokens,
                    cache_read_tokens,
                    cache_write_tokens,
                    cost_usd,
                    run_id,
                ),
            )

    def save_transcript(self, run_id: int, transcript: list[dict[str, Any]]) -> None:
        with self._db.tx() as cur:
            cur.execute("UPDATE runs SET transcript = ? WHERE id = ?", (_dumps(transcript), run_id))

    def finish(
        self,
        run_id: int,
        status: RunStatus,
        *,
        stop_reason: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._db.tx() as cur:
            cur.execute(
                """UPDATE runs SET status = ?, stop_reason = COALESCE(?, stop_reason),
                   error = ?, finished_at = ? WHERE id = ?""",
                (status, stop_reason, error, self._now, run_id),
            )

    def get(self, run_id: int) -> RunRecord | None:
        row = self._db.query_one("SELECT * FROM runs WHERE id = ?", (run_id,))
        return self._from_row(row) if row else None

    def list_all(self, limit: int = 50) -> list[RunRecord]:
        rows = self._db.query("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        return [self._from_row(r) for r in rows]

    def steps(self, run_id: int) -> list[RunStep]:
        rows = self._db.query("SELECT * FROM run_steps WHERE run_id = ? ORDER BY idx", (run_id,))
        return [
            RunStep(
                run_id=r["run_id"],
                idx=r["idx"],
                kind=r["kind"],
                name=r["name"],
                payload=json.loads(r["payload"]),
                created_at=_dt_required(r["created_at"]),
            )
            for r in rows
        ]

    @staticmethod
    def _from_row(row: sqlite3.Row) -> RunRecord:
        return RunRecord(
            id=row["id"],
            workflow=row["workflow"],
            thread_id=row["thread_id"],
            contact_id=row["contact_id"],
            event_id=row["event_id"],
            status=row["status"],
            model=row["model"],
            stop_reason=row["stop_reason"],
            steps=row["steps"],
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cache_read_tokens=row["cache_read_tokens"],
            cache_write_tokens=row["cache_write_tokens"],
            cost_usd=row["cost_usd"],
            started_at=_dt_required(row["started_at"]),
            finished_at=_dt(row["finished_at"]),
            error=row["error"],
            transcript=json.loads(row["transcript"]),
        )


class ApprovalRepo(_Repo):
    def create(
        self,
        *,
        workflow: str,
        tool: str,
        risk: Risk,
        proposed_input: dict[str, Any],
        summary: str,
        run_id: int | None,
        tool_call_id: str | None,
        contact_id: int | None,
        thread_id: str | None,
    ) -> Approval:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO approvals (status, workflow, tool, risk, proposed_input, summary,
                   run_id, tool_call_id, contact_id, thread_id, created_at)
                   VALUES ('pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    workflow,
                    tool,
                    risk,
                    _dumps(proposed_input),
                    summary,
                    run_id,
                    tool_call_id,
                    contact_id,
                    thread_id,
                    self._now,
                ),
            )
            approval_id = cur.lastrowid
        assert approval_id is not None
        approval = self.get(approval_id)
        assert approval is not None
        return approval

    def get(self, approval_id: int) -> Approval | None:
        row = self._db.query_one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        return self._from_row(row) if row else None

    def list_all(self, status: ApprovalStatus | None = None, limit: int = 100) -> list[Approval]:
        if status is None:
            rows = self._db.query("SELECT * FROM approvals ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = self._db.query(
                "SELECT * FROM approvals WHERE status = ? ORDER BY id LIMIT ?", (status, limit)
            )
        return [self._from_row(r) for r in rows]

    def claim(self, approval_id: int) -> bool:
        """Atomically move a pending approval to 'deciding'; False if already decided."""
        with self._db.tx() as cur:
            cur.execute(
                "UPDATE approvals SET status = 'deciding' WHERE id = ? AND status = 'pending'",
                (approval_id,),
            )
            return cur.rowcount == 1

    def resolve(
        self,
        approval_id: int,
        status: ApprovalStatus,
        *,
        decided_by: str,
        final_input: dict[str, Any] | None = None,
        note: str | None = None,
        result: Any = None,
    ) -> Approval:
        with self._db.tx() as cur:
            cur.execute(
                """UPDATE approvals SET status = ?, final_input = ?, decided_at = ?,
                   decided_by = ?, note = ?, result = ? WHERE id = ?""",
                (
                    status,
                    _dumps(final_input) if final_input is not None else None,
                    self._now,
                    decided_by,
                    note,
                    _dumps(result),
                    approval_id,
                ),
            )
        approval = self.get(approval_id)
        assert approval is not None
        return approval

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Approval:
        status = row["status"]
        return Approval(
            id=row["id"],
            status="pending" if status == "deciding" else status,
            workflow=row["workflow"],
            tool=row["tool"],
            risk=row["risk"],
            proposed_input=json.loads(row["proposed_input"]),
            final_input=json.loads(row["final_input"]) if row["final_input"] else None,
            summary=row["summary"],
            run_id=row["run_id"],
            tool_call_id=row["tool_call_id"],
            contact_id=row["contact_id"],
            thread_id=row["thread_id"],
            created_at=_dt_required(row["created_at"]),
            decided_at=_dt(row["decided_at"]),
            decided_by=row["decided_by"],
            note=row["note"],
            result=json.loads(row["result"]) if row["result"] else None,
        )


class AuditRepo(_Repo):
    """Append-only audit log. Callers are responsible for not putting raw PII in ``details``."""

    def record(
        self, actor: str, action: str, *, subject: str | None = None, **details: Any
    ) -> None:
        with self._db.tx() as cur:
            cur.execute(
                "INSERT INTO audit_log (ts, actor, action, subject, details) VALUES (?,?,?,?,?)",
                (self._now, actor, action, subject, _dumps(details)),
            )

    def list_all(self, limit: int = 100, action_prefix: str | None = None) -> list[AuditEntry]:
        if action_prefix:
            rows = self._db.query(
                "SELECT * FROM audit_log WHERE action LIKE ? ORDER BY id LIMIT ?",
                (f"{action_prefix}%", limit),
            )
        else:
            rows = self._db.query("SELECT * FROM audit_log ORDER BY id LIMIT ?", (limit,))
        return [
            AuditEntry(
                id=r["id"],
                ts=_dt_required(r["ts"]),
                actor=r["actor"],
                action=r["action"],
                subject=r["subject"],
                details=json.loads(r["details"]),
            )
            for r in rows
        ]


class KVStore(_Repo):
    """A namespaced JSON key/value store (one namespace per pack)."""

    def __init__(self, db: Database, namespace: str) -> None:
        super().__init__(db)
        self.namespace = namespace

    def get(self, key: str, default: Any = None) -> Any:
        row = self._db.query_one(
            "SELECT value FROM kv WHERE namespace = ? AND key = ?", (self.namespace, key)
        )
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value: Any) -> None:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO kv (namespace, key, value, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value,
                   updated_at = excluded.updated_at""",
                (self.namespace, key, _dumps(value), self._now),
            )

    def delete(self, key: str) -> None:
        with self._db.tx() as cur:
            cur.execute("DELETE FROM kv WHERE namespace = ? AND key = ?", (self.namespace, key))

    def keys(self, prefix: str = "") -> list[str]:
        rows = self._db.query(
            "SELECT key FROM kv WHERE namespace = ? AND key LIKE ? ORDER BY key",
            (self.namespace, f"{prefix}%"),
        )
        return [r["key"] for r in rows]


class OutboxRepo(_Repo):
    def enqueue(
        self,
        contact_id: int,
        channel: str,
        text: str,
        not_before: datetime,
        *,
        reason: str,
        workflow: str | None,
        message_type: str | None = None,
    ) -> OutboxItem:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO outbox (contact_id, channel, text, not_before, status, reason,
                   workflow, created_at, message_type)
                   VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?)""",
                (
                    contact_id,
                    channel,
                    text,
                    _ts(not_before),
                    reason,
                    workflow,
                    self._now,
                    message_type,
                ),
            )
            item_id = cur.lastrowid
        assert item_id is not None
        return self._get(item_id)

    def due(self, now: datetime) -> list[OutboxItem]:
        rows = self._db.query(
            "SELECT * FROM outbox WHERE status = 'queued' AND not_before <= ? ORDER BY id",
            (_ts(now),),
        )
        return [self._from_row(r) for r in rows]

    def mark(self, item_id: int, status: str, reason: str | None = None) -> None:
        with self._db.tx() as cur:
            cur.execute(
                "UPDATE outbox SET status = ?, reason = COALESCE(?, reason) WHERE id = ?",
                (status, reason, item_id),
            )

    def list_all(self) -> list[OutboxItem]:
        return [self._from_row(r) for r in self._db.query("SELECT * FROM outbox ORDER BY id")]

    def _get(self, item_id: int) -> OutboxItem:
        row = self._db.query_one("SELECT * FROM outbox WHERE id = ?", (item_id,))
        assert row is not None
        return self._from_row(row)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> OutboxItem:
        return OutboxItem(
            id=row["id"],
            contact_id=row["contact_id"],
            channel=row["channel"],
            text=row["text"],
            not_before=_dt_required(row["not_before"]),
            status=row["status"],
            reason=row["reason"],
            created_at=_dt_required(row["created_at"]),
            workflow=row["workflow"],
            message_type=row["message_type"],
        )


class ScheduleStateRepo(_Repo):
    def last_fired(self, workflow: str) -> datetime | None:
        row = self._db.query_one(
            "SELECT last_fired_at FROM schedule_state WHERE workflow = ?", (workflow,)
        )
        return _dt(row["last_fired_at"]) if row else None

    def set_last_fired(self, workflow: str, when: datetime) -> None:
        with self._db.tx() as cur:
            cur.execute(
                """INSERT INTO schedule_state (workflow, last_fired_at) VALUES (?, ?)
                   ON CONFLICT(workflow) DO UPDATE SET last_fired_at = excluded.last_fired_at""",
                (workflow, _ts(when)),
            )


class Database:
    """A SQLite database plus its repositories. Use ``":memory:"`` for tests."""

    def __init__(self, path: str | Path = ":memory:", *, clock: Clock | None = None) -> None:
        self.path = str(path)
        self.clock: Clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self.contacts = ContactRepo(self)
        self.optouts = OptOutRepo(self)
        self.threads = ThreadRepo(self)
        self.messages = MessageRepo(self)
        self.runs = RunRepo(self)
        self.approvals = ApprovalRepo(self)
        self.audit = AuditRepo(self)
        self.outbox = OutboxRepo(self)
        self.schedules = ScheduleStateRepo(self)

    def _migrate(self) -> None:
        """Additive column migrations for databases created by older versions."""
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(outbox)")}
        if "message_type" not in columns:
            self._conn.execute("ALTER TABLE outbox ADD COLUMN message_type TEXT")

    def kv(self, namespace: str) -> KVStore:
        return KVStore(self, namespace)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Cursor]:
        """Run statements in a single IMMEDIATE transaction."""
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            else:
                cur.execute("COMMIT")
            finally:
                cur.close()

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(sql, params).fetchone()
            return row

    def close(self) -> None:
        with self._lock:
            self._conn.close()
