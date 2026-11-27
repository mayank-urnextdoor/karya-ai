"""Read models for the dashboard: turn engine/storage records into plain view objects.

Everything here is synchronous and side-effect free so it can be unit tested without
HTTP. Customer text is passed through as-is; Jinja autoescaping renders it safely.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from croniter import croniter

from karya.engine import Engine
from karya.models import Approval, ContactRecord, MessageRecord, RunRecord, RunStep
from karya.workflows import OnEvent, OnMessage, OnSchedule, Workflow

__all__ = [
    "ApprovalView",
    "RunView",
    "ThreadSummary",
    "TimelineItem",
    "WorkflowView",
    "approval_view",
    "audit_entries",
    "humanize",
    "message_field",
    "recent_decisions",
    "run_views",
    "thread_summaries",
    "thread_timeline",
    "workflow_views",
]

RISK_LABELS = {
    "read": ("Looks up data", "neutral"),
    "write": ("Changes records", "info"),
    "send": ("Sends a message", "warn"),
    "money": ("Involves money", "danger"),
}
CATEGORY_LABELS = {
    "medical": "Medical question",
    "complaint": "Complaint",
    "billing": "Billing",
    "other": "Needs you",
}
CHANNEL_LABELS = {
    "whatsapp": "WhatsApp",
    "email": "Email",
    "simulator": "Test chat",
    "sms": "SMS",
}
MESSAGE_FIELDS = ("draft_reply", "text", "message", "body")


ACRONYMS = {"faq": "FAQ", "upi": "UPI", "sms": "SMS", "ai": "AI"}


def humanize(name: str) -> str:
    """``book_appointment`` -> ``Book appointment``; ``clinic.faq`` -> ``FAQ``."""
    words = name.rsplit(".", 1)[-1].replace("_", " ").split()
    words = [ACRONYMS.get(w.lower(), w) for w in words]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def channel_label(channel: str | None) -> str:
    if not channel:
        return "-"
    return CHANNEL_LABELS.get(channel, humanize(channel))


def message_field(proposed: dict[str, Any]) -> str | None:
    """The input field holding customer-facing text, if the tool has one."""
    for key in MESSAGE_FIELDS:
        if isinstance(proposed.get(key), str):
            return key
    return None


# ----------------------------------------------------------------- approvals
@dataclass
class ApprovalView:
    approval: Approval
    title: str
    workflow_label: str
    risk_label: str
    risk_tone: str
    recipient: str | None
    channel: str | None
    message_key: str | None
    message: str | None
    category: str | None
    details: list[tuple[str, str]]
    customer_said: str | None
    thread_id: str | None
    json_input: str

    @property
    def id(self) -> int:
        return self.approval.id


def approval_view(engine: Engine, approval: Approval) -> ApprovalView:
    proposed = approval.final_input or approval.proposed_input
    key = message_field(proposed)
    contact = engine.db.contacts.get(approval.contact_id) if approval.contact_id else None
    channel = engine.db.threads.channel(approval.thread_id) if approval.thread_id else None
    category: str | None = None
    details: list[tuple[str, str]] = []

    if approval.tool == "escalate_to_owner":
        category = CATEGORY_LABELS.get(str(proposed.get("category")), "Needs you")
        recipient = _contact_label(contact)
        title = f"{category} from {recipient or 'a customer'}"
        if proposed.get("summary"):
            details.append(("What the assistant noticed", str(proposed["summary"])))
    elif approval.tool == "send_message":
        recipient = str(
            proposed.get("name") or proposed.get("phone") or proposed.get("email") or "customer"
        )
        reach = proposed.get("phone") or proposed.get("email")
        if reach and reach != recipient:
            recipient = f"{recipient} ({reach})"
        channel = str(proposed.get("channel") or channel or engine.profile.owner_channel)
        title = f"Send a message to {proposed.get('name') or reach or 'a customer'}"
    else:
        recipient = _contact_label(contact)
        title = approval.summary or humanize(approval.tool)
        for name, value in proposed.items():
            if name == key:
                continue
            details.append((humanize(name), _plain(value)))

    risk_label, risk_tone = RISK_LABELS.get(approval.risk, (approval.risk, "neutral"))
    return ApprovalView(
        approval=approval,
        title=title,
        workflow_label=workflow_label(engine, approval.workflow),
        risk_label=risk_label,
        risk_tone=risk_tone,
        recipient=recipient,
        channel=channel,
        message_key=key,
        message=str(proposed[key]) if key else None,
        category=category,
        details=details,
        customer_said=_customer_said(engine, approval),
        thread_id=approval.thread_id,
        json_input=json.dumps(proposed, ensure_ascii=False, indent=2),
    )


def recent_decisions(engine: Engine, limit: int = 8) -> list[ApprovalView]:
    decided = [a for a in engine.db.approvals.list_all(limit=60) if a.status != "pending"]
    decided.sort(key=lambda a: a.decided_at or a.created_at, reverse=True)
    return [approval_view(engine, a) for a in decided[:limit]]


def workflow_label(engine: Engine, qualified: str) -> str:
    wf = engine.workflows.get(qualified)
    return wf.description if wf and wf.description else humanize(qualified)


def _contact_label(contact: ContactRecord | None) -> str | None:
    if contact is None:
        return None
    return contact.name or contact.phone or contact.email


def _customer_said(engine: Engine, approval: Approval) -> str | None:
    if not approval.thread_id:
        return None
    row = engine.db.query_one(
        """SELECT text FROM messages WHERE thread_id = ? AND direction = 'in'
           AND created_at <= ? ORDER BY id DESC LIMIT 1""",
        (approval.thread_id, approval.created_at.isoformat()),
    )
    return str(row["text"]) if row else None


def _plain(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ", ".join(_plain(v) for v in value)
    if isinstance(value, dict):
        return ", ".join(f"{humanize(str(k))}: {_plain(v)}" for k, v in value.items())
    return "-" if value is None else str(value)


# ------------------------------------------------------------- conversations
@dataclass
class ThreadSummary:
    id: str
    channel: str
    contact_id: int | None
    name: str
    reach: str | None
    opted_out: bool
    last_text: str
    last_direction: str
    updated_at: datetime
    pending: int


def thread_summaries(engine: Engine, limit: int = 100) -> list[ThreadSummary]:
    rows = engine.db.query(
        """SELECT t.id, t.channel, t.contact_id, t.updated_at,
                  c.name, c.phone, c.email, o.contact_id IS NOT NULL AS opted_out,
                  (SELECT text FROM messages m WHERE m.thread_id = t.id
                     ORDER BY m.id DESC LIMIT 1) AS last_text,
                  (SELECT direction FROM messages m WHERE m.thread_id = t.id
                     ORDER BY m.id DESC LIMIT 1) AS last_direction,
                  (SELECT COUNT(*) FROM approvals a WHERE a.thread_id = t.id
                     AND a.status IN ('pending', 'deciding')) AS pending
           FROM threads t
           LEFT JOIN contacts c ON c.id = t.contact_id
           LEFT JOIN opt_outs o ON o.contact_id = t.contact_id
           ORDER BY t.updated_at DESC LIMIT ?""",
        (limit,),
    )
    return [
        ThreadSummary(
            id=r["id"],
            channel=r["channel"],
            contact_id=r["contact_id"],
            name=r["name"] or r["phone"] or r["email"] or "Unknown",
            reach=r["phone"] or r["email"],
            opted_out=bool(r["opted_out"]),
            last_text=r["last_text"] or "",
            last_direction=r["last_direction"] or "in",
            updated_at=datetime.fromisoformat(r["updated_at"]),
            pending=int(r["pending"]),
        )
        for r in rows
    ]


@dataclass
class TimelineItem:
    kind: str  # "message" | "run"
    message: MessageRecord | None = None
    run: RunRecord | None = None
    steps: list[RunStep] = field(default_factory=list)


def thread_messages(engine: Engine, thread_id: str, limit: int = 300) -> list[MessageRecord]:
    rows = engine.db.query(
        """SELECT * FROM (SELECT * FROM messages WHERE thread_id = ? ORDER BY id DESC LIMIT ?)
           ORDER BY id""",
        (thread_id, limit),
    )
    return [
        MessageRecord(
            id=r["id"],
            thread_id=r["thread_id"],
            contact_id=r["contact_id"],
            direction=r["direction"],
            channel=r["channel"],
            text=r["text"],
            created_at=datetime.fromisoformat(r["created_at"]),
            run_id=r["run_id"],
            status=r["status"],
        )
        for r in rows
    ]


def thread_timeline(engine: Engine, thread_id: str) -> list[TimelineItem]:
    """Messages in order, with each agent run's steps placed before the run's first reply."""
    run_ids = [
        int(r["id"])
        for r in engine.db.query(
            "SELECT id FROM runs WHERE thread_id = ? ORDER BY id", (thread_id,)
        )
    ]
    shown: set[int] = set()
    items: list[TimelineItem] = []

    def add_run(run_id: int) -> None:
        run = engine.db.runs.get(run_id)
        if run is None:
            return
        steps = [s for s in engine.db.runs.steps(run_id) if s.kind in ("tool", "approval")]
        items.append(TimelineItem(kind="run", run=run, steps=steps))
        shown.add(run_id)

    for msg in thread_messages(engine, thread_id):
        if msg.direction == "out" and msg.run_id is not None and msg.run_id not in shown:
            add_run(msg.run_id)
        items.append(TimelineItem(kind="message", message=msg))
    for run_id in run_ids:
        if run_id not in shown:
            add_run(run_id)
    return items


MANUAL_NAMESPACE = "dashboard"


def mark_manual(engine: Engine, message_id: int) -> None:
    """Remember that the owner typed this message (so threads can say "You")."""
    engine.db.kv(MANUAL_NAMESPACE).set(f"manual:{message_id}", True)


def manual_message_ids(engine: Engine) -> set[int]:
    keys = engine.db.kv(MANUAL_NAMESPACE).keys("manual:")
    return {int(k.split(":", 1)[1]) for k in keys}


def sender_label(message: MessageRecord, manual_ids: set[int]) -> str:
    if message.direction == "in":
        return "Customer"
    if message.run_id is not None:
        return "Assistant"
    return "You" if message.id in manual_ids else "Automatic message"


def step_text(step: RunStep) -> str:
    """One readable line for a run step."""
    payload = step.payload
    name = humanize(step.name or step.kind)
    if step.kind == "approval":
        verb = {"executed": "approved", "rejected": "rejected", "failed": "approved (failed)"}
        return f"You {verb.get(str(payload.get('status')), payload.get('status'))} {name.lower()}"
    status = payload.get("status")
    if payload.get("approval_id"):
        return f"{name}: waiting for your approval (#{payload['approval_id']})"
    if status == "ok":
        return f"{name}: done"
    if status == "not_allowed":
        return f"{name}: blocked (not allowed in this workflow)"
    error = f" - {payload['error']}" if payload.get("error") else ""
    return f"{name}: {status or 'error'}{error}"


def step_args(step: RunStep) -> str:
    value = step.payload.get("input")
    if not value:
        return ""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------- runs/audit
@dataclass
class RunView:
    run: RunRecord
    workflow_label: str
    contact: str | None
    steps: list[RunStep]

    @property
    def tokens(self) -> int:
        return self.run.input_tokens + self.run.output_tokens


def run_views(engine: Engine, limit: int = 50) -> list[RunView]:
    runs = engine.db.runs.list_all(limit=limit)
    views = []
    for run in runs:
        contact = engine.db.contacts.get(run.contact_id) if run.contact_id else None
        views.append(
            RunView(
                run=run,
                workflow_label=workflow_label(engine, run.workflow),
                contact=_contact_label(contact),
                steps=engine.db.runs.steps(run.id),
            )
        )
    return views


AUDIT_FILTERS = {
    "": "Everything",
    "approval.": "Approvals",
    "message.": "Messages",
    "consent.": "Opt-in / opt-out",
    "workflow.": "Workflow switches",
    "schedule.": "Scheduler",
    "owner.": "Owner notifications",
    "dashboard.": "Dashboard sign-ins",
    "event.": "Unrouted events",
}


def audit_entries(
    engine: Engine, *, action_prefix: str = "", actor: str = "", limit: int = 200
) -> list[dict[str, Any]]:
    clauses, params = [], []
    if action_prefix:
        clauses.append("action LIKE ?")
        params.append(f"{action_prefix}%")
    if actor:
        clauses.append("actor LIKE ?")
        params.append(f"{actor}%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = engine.db.query(
        f"SELECT * FROM audit_log {where} ORDER BY id DESC LIMIT ?",  # noqa: S608 - fixed clauses
        (*params, limit),
    )
    return [
        {
            "id": r["id"],
            "ts": datetime.fromisoformat(r["ts"]),
            "actor": r["actor"],
            "action": r["action"],
            "subject": r["subject"],
            "details": json.loads(r["details"]),
        }
        for r in rows
    ]


def audit_actors(engine: Engine) -> list[str]:
    rows = engine.db.query("SELECT DISTINCT actor FROM audit_log ORDER BY actor")
    return [str(r["actor"]) for r in rows]


# ----------------------------------------------------------------- workflows
@dataclass
class WorkflowView:
    workflow: Workflow
    label: str
    kind: str
    trigger: str
    trigger_detail: str | None
    asks_first: list[str]
    runs_alone: list[str]
    enabled: bool
    next_run: datetime | None


def describe_cron(cron: str) -> str:
    parts = cron.split()
    days = {"0": "Sun", "1": "Mon", "2": "Tue", "3": "Wed", "4": "Thu", "5": "Fri", "6": "Sat"}
    if len(parts) == 5 and parts[0].isdigit() and parts[1].isdigit() and parts[2:4] == ["*", "*"]:
        at = f"{int(parts[1]):02d}:{int(parts[0]):02d}"
        if parts[4] == "*":
            return f"Every day at {at}"
        names = [days.get(d) for d in parts[4].split(",")]
        if all(names):
            return f"Every {', '.join(n for n in names if n)} at {at}"
    return f"On the schedule '{cron}'"


def workflow_views(engine: Engine) -> dict[str, list[WorkflowView]]:
    disabled = engine.disabled_workflows()
    now_local = engine.profile.local(engine.clock.now())
    grouped: dict[str, list[WorkflowView]] = {}
    for pack in engine.packs:
        views = []
        for wf in pack.workflows:
            name = pack.qualified(wf)
            loaded = engine.workflows.get(name)
            if loaded is None:  # switched off in karya.yaml
                continue
            trigger, detail, next_run = _trigger(loaded, now_local)
            asks: list[str] = []
            alone: list[str] = []
            for tool_name in loaded.tools:
                tool = engine.tools[tool_name]
                (asks if loaded.approval.requires_approval(tool) else alone).append(
                    humanize(tool_name)
                )
            views.append(
                WorkflowView(
                    workflow=loaded,
                    label=humanize(wf.name),
                    kind="Assistant (AI)" if loaded.uses_llm else "Automatic",
                    trigger=trigger,
                    trigger_detail=detail,
                    asks_first=asks,
                    runs_alone=alone,
                    enabled=name not in disabled,
                    next_run=next_run,
                )
            )
        grouped[pack.title] = views
    return grouped


def _trigger(wf: Workflow, now_local: datetime) -> tuple[str, str | None, datetime | None]:
    trig = wf.trigger
    if isinstance(trig, OnMessage):
        where = f" on {', '.join(channel_label(c) for c in trig.channels)}" if trig.channels else ""
        words = list(trig.keywords)
        detail = None
        if words:
            shown = ", ".join(words[:8]) + (f" and {len(words) - 8} more" if len(words) > 8 else "")
            detail = f"Words it listens for: {shown}"
        if trig.default:
            return (
                f"Customer messages{where}, and anything no other workflow picks up",
                detail,
                None,
            )
        return f"Customer messages{where} about this topic", detail, None
    if isinstance(trig, OnSchedule):
        nxt = croniter(trig.cron, now_local).get_next(datetime)
        return describe_cron(trig.cron), None, nxt
    if isinstance(trig, OnEvent):
        return f"When '{trig.type}' happens", None, None
    return "Unknown trigger", None, None  # pragma: no cover


def recent_inbound(engine: Engine, thread_id: str, within: timedelta) -> bool:
    row = engine.db.query_one(
        """SELECT created_at FROM messages WHERE thread_id = ? AND direction = 'in'
           ORDER BY id DESC LIMIT 1""",
        (thread_id,),
    )
    if row is None:
        return False
    return engine.clock.now() - datetime.fromisoformat(row["created_at"]) <= within
