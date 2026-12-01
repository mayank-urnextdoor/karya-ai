# Database architecture

This file documents karya's storage layer end to end: the engine, every table, who reads
and writes it, the hot query paths, and the rules for changing the schema. It is written
for contributors and AI coding agents. The code is the source of truth; if this file and
`src/karya/storage.py` disagree, fix this file in the same pull request.

Line numbers below refer to the code at the time of writing. Search for the quoted
function name if they have drifted.

## 1. Overview

| topic | what the code does |
| --- | --- |
| Engine | SQLite through the standard library `sqlite3` module. No ORM, no SQLAlchemy. |
| Module | `src/karya/storage.py`: `Database` plus one repository class per concern, and `KVStore`. |
| DB file | `storage.path` in `karya.yaml` (`StorageSettings`, default `karya.db`). A relative path is resolved against the directory of the yaml file (`bootstrap.py:123-124`, `cli.py:329-330`). |
| Tests and demos | `Database(":memory:")`: `testing.py`, `demo.py`, `dashboard/demo.py`, `cli.py` (`simulate`). Every test runs on an in-memory database. |
| Connection | One `sqlite3.Connection` per `Database`, opened with `check_same_thread=False` and `isolation_level=None` (autocommit; transactions are explicit). Rows come back as `sqlite3.Row`. |
| Pragmas | `foreign_keys = ON` always. `journal_mode = WAL` for file databases only. Nothing else is set, so `synchronous` is the SQLite default (`FULL`) and the busy timeout is the Python default (5 seconds). |
| Timestamps | ISO-8601 strings with a UTC offset, produced from the injected `Clock` (`_ts`, `storage.py:146`). Tests use `FakeClock`, so stored times are deterministic. Comparisons such as `created_at >= ?` are string comparisons, which are correct only because every value is written by `_ts` in the same format. |
| JSON | Structured values (`runs.transcript`, `run_steps.payload`, `approvals.*_input`, `approvals.result`, `audit_log.details`, `kv.value`) are stored as TEXT via `_dumps` (`json.dumps(..., sort_keys=True, ensure_ascii=False, default=str)`). |
| Records | Rows are mapped to pydantic models in `karya.models` (`ContactRecord`, `MessageRecord`, `RunRecord`, `RunStep`, `Approval`, `AuditEntry`, `OutboxItem`). |

### Schema creation and migrations

There is no migration framework. On every open, `Database.__init__` (`storage.py:746`):

1. runs the whole `_SCHEMA` script (`storage.py:50-143`), which is made only of
   `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS`, so it is idempotent;
2. calls `_migrate()` (`storage.py:771-775`), which holds hand-written additive steps for
   databases created by older versions. Today there is exactly one: add
   `outbox.message_type` if `PRAGMA table_info(outbox)` does not list it;
3. inserts `meta.schema_version = SCHEMA_VERSION` (currently `1`) with `INSERT OR IGNORE`.

The stored `schema_version` is written once and never read or bumped. Migrations are
detected by inspecting the live schema, not by version number. See section 6 for how to
add one.

### Transactions, WAL and concurrency

- **Writes** go through `Database.tx()` (`storage.py:780-794`): take an in-process
  `threading.RLock`, run `BEGIN IMMEDIATE`, yield a cursor, then `COMMIT` (or `ROLLBACK` on
  any exception, including `CancelledError`). `BEGIN IMMEDIATE` takes SQLite's write lock up
  front, so two writers never deadlock on a lock upgrade.
- **Reads** go through `Database.query()` / `query_one()` (`storage.py:796-803`), which take
  the same lock and run in autocommit mode (each statement sees a consistent snapshot).
- **Inside one process** every database call is serialized by the RLock. Calls are
  synchronous and are made directly from async code on the event loop thread; they are
  short local transactions, so the loop is blocked only briefly. The engine additionally
  serializes events per conversation thread with asyncio locks (`engine.py`, `_thread_locks`).
- **Across processes** WAL lets a second process read while the server writes. The one
  real case is `karya approvals` (`cli.py:329-331`), which opens the same file read-mostly
  while `karya run` is live. Concurrent writers from two processes are not a supported
  setup: the second writer waits up to the 5 second busy timeout and then fails with
  `database is locked`. `ARCHITECTURE.md` lists "single-process SQLite" as a known
  limitation.
- **Repository granularity**: each repository method is its own transaction. A
  multi-step operation (for example "store an inbound message") is several commits, not
  one. See section 7.

## 2. Entity relationship diagram

Solid lines are declared `REFERENCES` constraints (enforced, `foreign_keys = ON`). Dashed
lines are logical links: the column holds the other table's id but there is no
constraint, so orphans are possible.

```mermaid
erDiagram
    contacts ||--o| opt_outs : "FK contact_id"
    contacts ||--o{ threads : "FK contact_id"
    contacts ||--o{ messages : "FK contact_id"
    contacts ||--o{ outbox : "FK contact_id"
    runs ||--o{ run_steps : "FK run_id"
    threads ||..o{ messages : "thread_id (logical)"
    threads ||..o{ runs : "thread_id (logical)"
    threads ||..o{ approvals : "thread_id (logical)"
    contacts ||..o{ runs : "contact_id (logical)"
    contacts ||..o{ approvals : "contact_id (logical)"
    runs ||..o{ messages : "run_id (logical)"
    runs ||..o{ approvals : "run_id (logical)"

    meta {
        TEXT key PK
        TEXT value
    }
    contacts {
        INTEGER id PK
        TEXT key UK "phone:+91... or email:..."
        TEXT name
        TEXT phone
        TEXT email
        TEXT created_at
    }
    opt_outs {
        INTEGER contact_id PK,FK
        TEXT opted_out_at
        TEXT keyword
    }
    threads {
        TEXT id PK "channel:contact_key by default"
        INTEGER contact_id FK
        TEXT channel
        TEXT last_workflow
        TEXT created_at
        TEXT updated_at
    }
    messages {
        INTEGER id PK
        TEXT thread_id
        INTEGER contact_id FK
        TEXT direction "in or out"
        TEXT channel
        TEXT text
        INTEGER run_id
        TEXT status "sent or failed"
        TEXT created_at
    }
    runs {
        INTEGER id PK
        TEXT workflow
        TEXT thread_id
        INTEGER contact_id
        TEXT event_id
        TEXT status
        TEXT model
        TEXT stop_reason
        INTEGER steps
        INTEGER input_tokens
        INTEGER output_tokens
        INTEGER cache_read_tokens
        INTEGER cache_write_tokens
        REAL cost_usd
        TEXT started_at
        TEXT finished_at
        TEXT error
        TEXT transcript "JSON"
    }
    run_steps {
        INTEGER id PK
        INTEGER run_id FK
        INTEGER idx
        TEXT kind
        TEXT name
        TEXT payload "JSON"
        TEXT created_at
    }
    approvals {
        INTEGER id PK
        TEXT status
        TEXT workflow
        TEXT tool
        TEXT risk
        TEXT proposed_input "JSON"
        TEXT final_input "JSON"
        TEXT summary
        INTEGER run_id
        TEXT tool_call_id
        INTEGER contact_id
        TEXT thread_id
        TEXT created_at
        TEXT decided_at
        TEXT decided_by
        TEXT note
        TEXT result "JSON"
    }
    audit_log {
        INTEGER id PK
        TEXT ts
        TEXT actor
        TEXT action
        TEXT subject
        TEXT details "JSON"
    }
    kv {
        TEXT namespace PK
        TEXT key PK
        TEXT value "JSON"
        TEXT updated_at
    }
    outbox {
        INTEGER id PK
        INTEGER contact_id FK
        TEXT channel
        TEXT text
        TEXT not_before
        TEXT status "queued, sent, blocked"
        TEXT reason
        TEXT workflow
        TEXT created_at
        TEXT message_type
    }
    schedule_state {
        TEXT workflow PK
        TEXT last_fired_at
    }
```

## 3. Table reference

All `INTEGER PRIMARY KEY` columns are SQLite rowid aliases. "Growth" describes the
current behaviour; no table has automatic pruning (see section 7).

### `meta`

- **Purpose**: database-level metadata. Only `schema_version` is stored.
- **Columns**: `key` TEXT PK, `value` TEXT NOT NULL.
- **Writers**: `storage:Database.__init__` (`INSERT OR IGNORE`). **Readers**: none.
- **Growth**: one row.

### `contacts`

- **Purpose**: one row per customer identity. `key` is `Contact.key` from `karya.events`
  (`phone:<E.164>` or `email:<address>`), the identity used everywhere in storage.
- **Columns**: `id` INTEGER PK, `key` TEXT NOT NULL UNIQUE, `name`, `phone`, `email` TEXT
  (nullable), `created_at` TEXT NOT NULL.
- **Indexes**: PK; `sqlite_autoindex_contacts_1` on `key` (from UNIQUE).
- **Relations**: parent of `opt_outs`, `threads`, `messages`, `outbox` (FK); logical parent
  of `runs.contact_id`, `approvals.contact_id`.
- **Writers**: `ContactRepo.upsert` (insert, or `COALESCE` update of name/phone/email on
  key conflict), called from `engine:Engine._handle_message`, `engine:Engine.run_workflow`,
  `engine:Engine._conversation`, `approvals:ToolGate` (approval creation),
  `outbound:OutboundGateway.send` path.
- **Readers**: `ContactRepo.by_key` / `get` / `list_all` (each LEFT JOINs `opt_outs` to fill
  `opted_out`). Callers: `outbound:OutboundGateway.flush_outbox`, `engine` approval resume,
  `dashboard/views:approval_view`, `dashboard/views:run_views`, `dashboard/routes` (thread
  page), `language:detected_language`, and the packs `ca_firm/tools:is_opted_out`,
  `coaching/tools`, `logistics`, `real_estate`, `retail`, `salon`. Raw SQL joins it in
  `connectors/whatsapp:last_inbound_at` and `dashboard/views:thread_summaries`.
- **Growth**: one row per distinct customer. Never deleted.

### `opt_outs`

- **Purpose**: consent state. A row means the contact has opted out of messages.
- **Columns**: `contact_id` INTEGER PK and FK to `contacts(id)`, `opted_out_at` TEXT NOT
  NULL, `keyword` TEXT (first 40 chars of the opt-out message).
- **Indexes**: PK only.
- **Writers**: `OptOutRepo.opt_out` (`INSERT OR IGNORE`, so the first opt-out time is
  kept) and `OptOutRepo.opt_in` (`DELETE`), both from `engine:Engine._handle_message`.
- **Readers**: joined by every `ContactRepo` read; `OptOutRepo.is_opted_out`;
  `dashboard/views:thread_summaries`.
- **Growth**: at most one row per contact.

### `threads`

- **Purpose**: one row per conversation. The id defaults to `<channel>:<contact key>`
  (`Event.thread_id`, `events.py:87-88`); connectors may supply their own (for example the
  email connector derives it from message headers).
- **Columns**: `id` TEXT PK, `contact_id` INTEGER FK (nullable), `channel` TEXT NOT NULL,
  `last_workflow` TEXT, `created_at`, `updated_at` TEXT NOT NULL.
- **Indexes**: PK only.
- **Writers**: `ThreadRepo.touch` (upsert, bumps `updated_at`) from
  `engine:Engine._handle_message` and `outbound:OutboundGateway` (after a send);
  `ThreadRepo.set_last_workflow` from `engine:Engine._handle_message` after routing.
- **Readers**: `ThreadRepo.last_workflow` (`workflows.py:352`, sticky routing);
  `ThreadRepo.channel` (`engine` approval resume, `dashboard/views:approval_view`,
  `dashboard/routes` thread page); raw SQL in `dashboard/routes.py:362` and
  `dashboard/views:thread_summaries`.
- **Growth**: one row per conversation. Never deleted.

### `messages`

- **Purpose**: every inbound and outbound message, the conversation history fed to the
  LLM, and the basis of the rate limits and service windows.
- **Columns**: `id` INTEGER PK, `thread_id` TEXT NOT NULL, `contact_id` INTEGER FK,
  `direction` TEXT CHECK in (`in`, `out`), `channel` TEXT, `text` TEXT, `run_id` INTEGER
  (the run that produced an outbound message; NULL for inbound, manual and automatic
  messages), `status` TEXT default `sent` (`sent` or `failed`), `created_at` TEXT.
- **Indexes**: `ix_messages_thread (thread_id, id)`;
  `ix_messages_contact (contact_id, direction, created_at)`.
- **Writers**: `MessageRepo.add` from `engine:Engine._handle_message` (inbound) and
  `outbound:OutboundGateway` (outbound, after the connector returns).
- **Readers**: `MessageRepo.history` (`engine:Engine._conversation`,
  `packs/real_estate`), `MessageRepo.last_inbound_at` (`outbound`, reactive window),
  `MessageRepo.count_outbound_since` (`outbound`, per-contact hourly cap); raw SQL in
  `language:detected_language` (fallback scan), `connectors/whatsapp:last_inbound_at`
  (24 hour service window), `dashboard/views:_customer_said`, `thread_summaries`,
  `thread_messages`.
- **Growth**: unbounded, roughly two rows per customer exchange. Never deleted. Holds raw
  message bodies (PII).

### `runs`

- **Purpose**: one row per workflow execution (LLM or deterministic handler), with token
  usage, cost estimate and the final transcript.
- **Columns**: `id` INTEGER PK, `workflow` TEXT, `thread_id` TEXT, `contact_id` INTEGER,
  `event_id` TEXT, `status` TEXT (`running`, `completed`, `refused`, `max_steps`,
  `truncated`, `failed`, `skipped`), `model`, `stop_reason`, `steps` INTEGER, four token
  counters INTEGER, `cost_usd` REAL, `started_at`, `finished_at`, `error` TEXT,
  `transcript` TEXT JSON (default `[]`).
- **Indexes**: PK only.
- **Writers**: `RunRepo.start` (`engine:Engine.run_workflow`), `RunRepo.add_usage`
  (`agent.py:85`, once per model call), `RunRepo.save_transcript` and `RunRepo.finish`
  (`engine:Engine.run_workflow` and the approval resume path).
- **Readers**: `RunRepo.get` (`engine` approval resume, `cli` simulate,
  `dashboard/views:thread_timeline`), `RunRepo.list_all` (`app` `GET /runs`,
  `dashboard/views:run_views`, `demo`), `RunRepo.count_for_contact_since`
  (`engine:Engine._over_budget`, every inbound message); raw SQL in
  `dashboard/views:thread_timeline`.
- **Growth**: unbounded, one row per inbound message that is routed plus one per scheduled
  or event-driven run. `transcript` can be large (the whole model conversation).

### `run_steps`

- **Purpose**: the ordered trace of a run: model turns, tool calls, approvals, refusals,
  replies.
- **Columns**: `id` INTEGER PK, `run_id` INTEGER NOT NULL FK, `idx` INTEGER (position in
  the run, computed at insert), `kind` TEXT, `name` TEXT, `payload` TEXT JSON,
  `created_at` TEXT.
- **Indexes**: PK only. There is no index on `run_id` (see section 7).
- **Writers**: `RunRepo.add_step` from `agent.py:93,107,128` and `engine.py:467,495,652`.
- **Readers**: `RunRepo.steps` (`dashboard/views:run_views`, `thread_timeline`, `demo`).
- **Growth**: unbounded, several rows per run.

### `approvals`

- **Purpose**: tool calls held for the owner's decision (human in the loop).
- **Columns**: `id` INTEGER PK, `status` TEXT, `workflow`, `tool`, `risk` TEXT,
  `proposed_input` TEXT JSON, `final_input` TEXT JSON, `summary` TEXT, `run_id` INTEGER,
  `tool_call_id` TEXT, `contact_id` INTEGER, `thread_id` TEXT, `created_at`, `decided_at`,
  `decided_by`, `note` TEXT, `result` TEXT JSON.
- **Status lifecycle in the table**: `pending` -> `deciding` (`ApprovalRepo.claim`, an
  atomic compare-and-set that guards against double execution) -> `executed`, `failed` or
  `rejected` (`ApprovalRepo.resolve`). The model maps `deciding` back to `pending` when
  reading a row.
- **Indexes**: `ix_approvals_status (status, id)`.
- **Writers**: `ApprovalRepo.create` (`approvals:ToolGate`), `claim` and `resolve`
  (`engine:Engine.approve` / `reject`).
- **Readers**: `ApprovalRepo.get` (`engine`, `demo`, `dashboard/routes`),
  `ApprovalRepo.list_all` (`engine:Engine.pending_approvals`, `app` `GET /approvals`,
  `cli approvals`, `dashboard/views:recent_decisions`); raw SQL count in
  `dashboard/views:thread_summaries`.
- **Growth**: one row per gated tool call. Never deleted.

### `audit_log`

- **Purpose**: append-only record of security- and compliance-relevant actions
  (`consent.*`, `approval.*`, `message.sent`, `schedule.fired`, `dashboard.login`, ...).
  Callers must not put raw PII in `details`; use ids such as `contact:<id>`.
- **Columns**: `id` INTEGER PK, `ts`, `actor`, `action` TEXT NOT NULL, `subject` TEXT,
  `details` TEXT JSON.
- **Indexes**: PK only.
- **Writers**: `AuditRepo.record`, called from `engine`, `approvals`, `outbound`,
  `scheduler`, `app`, `dashboard/routes`, `connectors/whatsapp`, `connectors/email_imap`.
- **Readers**: `AuditRepo.list_all` (tests, tooling); raw SQL in
  `dashboard/views:audit_entries` and `audit_actors`.
- **Growth**: unbounded; several rows per message handled. Never deleted by design
  (it is an audit log), but there is no archival either.

### `kv`

- **Purpose**: namespaced JSON key/value store. Packs use it for idempotency markers and
  counters; core uses it for small state.
- **Columns**: `namespace` TEXT, `key` TEXT, `value` TEXT JSON, `updated_at` TEXT.
- **PK**: `(namespace, key)` (index `sqlite_autoindex_kv_1`).
- **Namespaces in use**:

  | namespace | owner | keys |
  | --- | --- | --- |
  | `<pack name>` | each pack through `ctx.kv` (`engine.py:386`) | idempotency keys such as `reminder:<event id>:<start>`, `fee:<id>:<due>:<step>`; counters `ids:<column>:<prefix>` (`tools:next_sequential_id`) |
  | `core` | `engine` (and `ctx.kv` for workflows outside a pack) | `workflows.disabled`, `run.unverified_sender:<run id>`, `budget.notice:<contact id>` |
  | `language` | `karya.language` | `owner:<contact key>`, `detected:<contact key>` |
  | `dashboard` | `dashboard/views` | `manual:<message id>` |
  | `connector.whatsapp` | `connectors/whatsapp:_already_seen` | `seen:<provider message id>` |
  | `connector.email` | `connectors/email_imap` | `seen:<Message-ID>`, `thread:<thread id>` |

- **Writers / readers**: `KVStore.get`, `set` (upsert), `delete`, `keys(prefix)`.
- **Growth**: unbounded. Almost every key is write-once; only `language` owner
  preferences and the `retail` pack's `low:<sku>` markers are ever deleted.

### `outbox`

- **Purpose**: proactive messages deferred by quiet hours, delivered later by the
  scheduler.
- **Columns**: `id` INTEGER PK, `contact_id` INTEGER NOT NULL FK, `channel`, `text`,
  `not_before` TEXT, `status` TEXT (`queued`, `sent`, `blocked`), `reason`, `workflow`,
  `created_at` TEXT, `message_type` TEXT (added by `_migrate`).
- **Indexes**: PK only.
- **Writers**: `OutboxRepo.enqueue` and `OutboxRepo.mark` (`outbound:OutboundGateway`).
- **Readers**: `OutboxRepo.due` (`outbound:OutboundGateway.flush_outbox`, every scheduler
  tick, default 30 seconds); `OutboxRepo.list_all` (tests).
- **Growth**: one row per deferred message; delivered rows stay with `status = 'sent'`.

### `schedule_state`

- **Purpose**: last fire time per scheduled workflow, so a restart neither re-fires nor
  silently skips a cron slot (missed slots are coalesced and audited).
- **Columns**: `workflow` TEXT PK, `last_fired_at` TEXT NOT NULL.
- **Writers / readers**: `ScheduleStateRepo.set_last_fired` / `last_fired`, from
  `scheduler:Scheduler.tick`.
- **Growth**: one row per scheduled workflow.

## 4. How packs use storage

Packs never open their own database and never create tables. They get two handles on
the `ToolContext` built by `engine:Engine.tool_context`:

- `ctx.kv`: a `KVStore` bound to the pack's own namespace (the pack name). This is the
  only storage a pack writes directly.
- `ctx.db`: the shared `Database`, for read-only lookups through repository methods
  (for example `ctx.db.contacts.by_key(contact.key)` to check `opted_out`, or
  `ctx.db.messages.history(...)`).

Business data (appointments, orders, fees, leads, stock) lives in the configured stores
(`ctx.connectors.sheets`, `ctx.connectors.calendar`), not in SQLite. Messages, runs,
approvals and audit rows are written by the core as a side effect of `wf.call_tool(...)`,
`ctx.outbound` and the engine; packs do not write those tables.

All 8 bundled packs (`ca_firm`, `clinic`, `coaching`, `logistics`, `real_estate`,
`restaurant`, `retail`, `salon`) follow the same pattern: a proactive handler builds a
deterministic key, returns early if `ctx.kv.get(key)` is set, does the work through a
tool, then stores `ctx.kv.set(key, {"status": ..., "approval_id": ...})`.

### Rules for pack authors

1. **Use `ctx.kv`, not SQL.** Do not call `ctx.db.query`, `ctx.db.tx` or any write method
   on `ctx.db` repositories. If you need a new kind of persistent record, propose a core
   repository method in a separate pull request.
2. **Make proactive work idempotent.** Key on the business identity and the slot, for
   example `reminder:<appointment id>:<start iso>`, so a scheduler retry or restart never
   sends twice (`PACK_AUTHORING.md`, checklist item 5).
3. **Keep keys bounded and meaningful.** Prefix every key with a short type
   (`reminder:`, `digest:`). Avoid keys that grow without limit per message; prefer one
   key per business object per slot.
4. **Keep values small JSON.** Status, ids, a date. Never store message bodies, full
   records or secrets in `kv`.
5. **Mind PII.** Prefer ids over phone numbers or emails inside keys. Contact keys already
   live in `contacts`; repeating them in `kv` keys spreads PII further.
6. **Do not name a pack after a core namespace** (`core`, `language`, `dashboard`,
   `connector.*` cannot collide because of the dot, but the first three can). Pack names
   are `[a-z0-9_]` (`pack.py:117`) and are not checked against these.
7. **`KVStore.keys(prefix)` is a `LIKE` match**: `_` and `%` in the prefix act as
   wildcards. Use prefixes without them, or filter the result.
8. **Read opt-out state through the contact record** (`ctx.db.contacts.by_key(...)`);
   the outbound gateway enforces consent anyway, but checking first avoids queuing work.

## 5. Hot query paths

Plans below are from `EXPLAIN QUERY PLAN` on the current schema.

| path | frequency | query (repository) | served by | plan notes |
| --- | --- | --- | --- | --- |
| Inbound: identify contact | every inbound message, plus every run | `ContactRepo.upsert` + `by_key` | `contacts.key` UNIQUE, `opt_outs` PK | index seek |
| Inbound: run budget | every inbound message | `RunRepo.count_for_contact_since` | none | full scan of `runs` |
| Inbound: LLM history | every LLM run on a message | `MessageRepo.history` | `ix_messages_thread` | index seek in id order; outer sort is on at most `limit` rows |
| Sticky routing | every routed message | `ThreadRepo.last_workflow` | `threads` PK | index seek |
| Run trace write | every model turn and tool call | `RunRepo.add_step` | none for the `idx` subquery | full scan of `run_steps` per insert |
| Outbound: hourly cap | every send | `MessageRepo.count_outbound_since` | `ix_messages_contact` | range seek on `(contact_id, direction, created_at)` |
| Outbound: reactive window | every send | `MessageRepo.last_inbound_at` | `ix_messages_contact` (covering) | seek, then temp B-tree to order by `id` |
| WhatsApp 24 h window | every WhatsApp send | raw SQL, `connectors/whatsapp.py:475` | `contacts.key`, `ix_messages_contact` | seek, then temp B-tree |
| Webhook / IMAP dedupe | every inbound provider message | `KVStore.get` / `set` | `kv` PK | index seek |
| Pack idempotency | every proactive item per tick | `KVStore.get` / `set` | `kv` PK | index seek |
| Scheduler outbox flush | every tick (30 s) | `OutboxRepo.due` | none | full scan of `outbox` |
| Pending approvals | API, CLI, dashboard | `ApprovalRepo.list_all(status=...)` | `ix_approvals_status` | index seek |
| Dashboard thread list | each page view | `dashboard/views:thread_summaries` | `ix_messages_thread` per thread | scan of `threads` plus temp sort on `updated_at`; two correlated subqueries per thread |
| Dashboard run list | each page view | `dashboard/views:run_views` | `runs` rowid | 1 + 2N queries; each `steps` call scans `run_steps` |
| Dashboard audit page | each page view | `dashboard/views:audit_entries`, `audit_actors` | none | full scan of `audit_log` |

## 6. Rules for altering the schema (checklist)

Use this checklist for any pull request that touches `_SCHEMA`, `_migrate` or a query.

- [ ] **Add the change to `_SCHEMA`** so a fresh database gets it. New tables and indexes
      must use `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`.
- [ ] **Add a migration step for existing databases** in `Database._migrate`
      (`storage.py:771`). Migrations must be:
  - additive (new table, new nullable column or column with a constant default, new
    index); never drop or rename a column in place;
  - idempotent and detected from the live schema (`PRAGMA table_info(<table>)`,
    `PRAGMA index_list(<table>)`), like the existing `outbox.message_type` step, because
    `_migrate` runs on every open;
  - safe on an empty database and on one created by every earlier release.

  A new column added only through `_SCHEMA` does nothing for existing files, because
  `CREATE TABLE IF NOT EXISTS` skips existing tables. A destructive change (rebuild a
  table, change a type) needs a copy-and-swap inside one transaction, a bump of
  `SCHEMA_VERSION` and a version check in `_migrate`; discuss it in an issue first.
- [ ] **Add a test** in `tests/test_storage.py` that opens a database with the old schema,
      runs `Database(...)`, and asserts the new column, table or index exists and old rows
      survive.
- [ ] **One index per lookup pattern.** Every new `WHERE` / `ORDER BY` combination on a
      table that grows with traffic needs an index whose leading columns match the
      equality filters, followed by the range or sort column. Do not add an index nobody
      queries; each one costs a write on every insert.
- [ ] **No unbounded growth without pruning.** A new table or `kv` key family that grows
      per message, per run or per day must ship with a retention rule (a prune method and
      a caller, for example from the scheduler) or a documented reason it must be kept
      forever (audit). Say which in the table reference (section 3).
- [ ] **Transactions and batching.** Put statements that must succeed together in one
      `with db.tx() as cur:` block. Do not open a transaction and then `await` inside it;
      keep transactions short and free of network calls. For bulk writes use
      `cur.executemany` in a single transaction instead of one `tx()` per row. Use
      `RETURNING` (SQLite 3.35+) or `cur.lastrowid` instead of a follow-up `SELECT` when
      you only need the new id.
- [ ] **Run `EXPLAIN QUERY PLAN`** on every new or changed query against a database with
      the new schema, and paste the plan in the pull request description. `SCAN <table>`
      on a growing table, or `USE TEMP B-TREE FOR ORDER BY` over an unbounded row set, needs
      an index or a written justification. Example:

      ```python
      from karya.storage import Database

      db = Database(":memory:")
      for row in db.query("EXPLAIN QUERY PLAN SELECT * FROM runs WHERE contact_id = ? "
                          "AND started_at >= ?", (1, "2026-01-01")):
          print(row["detail"])
      ```

- [ ] **Keep SQL inside `storage.py`** where practical. New raw `db.query(...)` calls in
      other modules make the hot paths harder to audit; if you add one, list it in
      section 5.
- [ ] **Bind parameters only.** Never format values into SQL strings. Dynamic `WHERE`
      clauses may only be assembled from fixed fragments (as in
      `dashboard/views:audit_entries`).
- [ ] **Update the models** in `karya.models` and the `_from_row` mapper, and the storage
      table in `ARCHITECTURE.md` section 8 if a public repository method changed.
- [ ] **Update this file**: the ER diagram, the table reference, section 5 if a hot path
      changed, and section 7 if you fixed or introduced a gap.

## 7. Known optimization gaps

Report only. None of these is fixed yet; each is a candidate for a focused pull request
that follows section 6.

### Missing indexes

1. **`runs` has no index on `contact_id, started_at`** (`storage.py:84-99`).
   `RunRepo.count_for_contact_since` (`storage.py:371-376`) is called by
   `engine:Engine._over_budget` (`engine.py:306`) on every inbound message and scans the
   whole table. Candidate: `CREATE INDEX ix_runs_contact ON runs(contact_id, started_at)`.
2. **`run_steps` has no index on `run_id`** (`storage.py:100-107`). `RunRepo.add_step`
   computes `idx` with `SELECT COUNT(*) FROM run_steps WHERE run_id = ?`
   (`storage.py:382`), a full scan on every insert, and `RunRepo.steps`
   (`storage.py:441`) scans and sorts. Candidate: `ix_run_steps_run ON run_steps(run_id, idx)`.
   The `COUNT(*)` approach can also produce duplicate `idx` values if two processes
   write the same run, since nothing enforces uniqueness.
3. **`runs` has no index on `thread_id`**: `dashboard/views:thread_timeline`
   (`dashboard/views.py:277`) scans `runs` per thread page.
4. **`outbox` has no index for the due scan**: `OutboxRepo.due` (`storage.py:689-694`)
   scans the whole table every scheduler tick (`scheduler.py:84` ->
   `outbound.py:187`), and delivered rows are never removed. Candidate: a partial index
   `ON outbox(not_before) WHERE status = 'queued'`.
5. **`audit_log` has no index on `action` or `actor`**: `AuditRepo.list_all`
   (`storage.py:605,609`), `dashboard/views:audit_entries` (`dashboard/views.py:401`) and
   `audit_actors` (`dashboard/views.py:418`, `SELECT DISTINCT actor`) scan the full log.
   The `LIKE` prefix filters also cannot use an ordinary index because SQLite `LIKE` is
   case-insensitive by default.
6. **`ix_messages_contact` does not serve "latest by id"**: `MessageRepo.last_inbound_at`
   (`storage.py:321-325`), `connectors/whatsapp.py:475` and the language fallback scan
   (`language.py:190`) filter on `(contact_id, direction)` but order by `id`, so SQLite
   collects every matching row and sorts it. Ordering by `created_at DESC` (equivalent
   given monotonic ids and clock) or an index ending in `id` would make it a single seek.
7. **`threads` has no index on `updated_at`**: `dashboard/views:thread_summaries`
   (`dashboard/views.py:209-222`) sorts all threads, and its pending-approvals subquery
   uses `ix_approvals_status` rather than `thread_id`.
8. **`KVStore.keys` cannot range-scan** (`storage.py:649-654`): the `LIKE ?` prefix is
   evaluated against every key in the namespace. `dashboard/views:manual_message_ids`
   (`dashboard/views.py:310`) loads every `manual:` key on each thread page view.
   `_` and `%` in the prefix are also unescaped wildcards.

### Unbounded growth (no pruning anywhere)

9. Nothing in `src/` deletes from `messages`, `runs`, `run_steps`, `audit_log`,
   `approvals` or `outbox`, and there is no `VACUUM` or archival path. `runs.transcript`
   stores the full model conversation per run (`storage.py:413-415`).
10. **Write-once `kv` key families with no expiry**: `connector.whatsapp` `seen:<id>`
    (`connectors/whatsapp.py:433-437`) and `connector.email` `seen:<id>`
    (`connectors/email_imap.py:647-650`), one row per inbound provider message;
    `dashboard` `manual:<message id>` (`dashboard/views.py:306`); `core`
    `run.unverified_sender:<run id>` (`engine.py:415`); per-day pack keys such as
    `doubts:<student>:<date>` (`packs/coaching/tools.py:532`) and
    `digest:<rider>:<date>` (`packs/logistics/__init__.py:244`). Dedupe keys only need to
    outlive the provider's redelivery window.

### Transactions and round trips

11. **One commit per repository call.** Storing one inbound message is at least four
    separate `BEGIN IMMEDIATE ... COMMIT` cycles (`engine.py:259-263`: contact upsert,
    thread touch, message insert, language `kv` write), and a send adds more
    (`outbound.py:258-268`). With `synchronous = FULL` (the default; not set at
    `storage.py:750-754`) each commit syncs the WAL. `PRAGMA synchronous = NORMAL` is the
    usual WAL setting, and a combined repository method could write the inbound trio in
    one transaction.
12. **Read-back after write.** `ContactRepo.upsert` (`storage.py:184`),
    `MessageRepo.add` (`storage.py:294`), `ApprovalRepo.create` (`storage.py:512`),
    `ApprovalRepo.resolve` (`storage.py:562`) and `OutboxRepo.enqueue` (`storage.py:687`)
    each issue a second `SELECT` after committing. `RETURNING *` would do it in one
    statement. `contacts.upsert` is also called up to three times per message
    (`engine.py:259`, `engine.py:404`, `engine.py:525`).
13. **N+1 queries in the dashboard run list**: `dashboard/views:run_views`
    (`dashboard/views.py:360-370`) runs `contacts.get` and `runs.steps` per run, and
    `RunRepo.list_all` (`storage.py:436-438`) selects and JSON-parses every `transcript`
    (`storage.py:474`). `GET /runs` (`app.py:210`) parses up to 500 transcripts and then
    discards them.

### Schema hygiene

14. **`schema_version` is write-only** (`storage.py:48`, `storage.py:757-760`): it is
    never read or bumped, so there is no way to tell which migrations an existing file
    has had beyond inspecting columns.
15. **Missing foreign keys**: `messages.thread_id`, `messages.run_id`, `runs.contact_id`,
    `runs.thread_id` and all of `approvals.run_id`, `contact_id`, `thread_id` have no
    `REFERENCES` clause (`storage.py:71-117`), so orphans are possible and SQLite cannot
    help keep them consistent.
16. **Stuck `deciding` approvals**: `ApprovalRepo.claim` (`storage.py:529-536`) moves a row
    to `deciding` before the tool runs (`engine.py:578`). If the process stops before
    `resolve`, the row stays `deciding` forever and no longer matches
    `list_all(status="pending")` (`storage.py:525`), so it disappears from the owner's
    queue. There is no recovery sweep.
17. **No explicit busy timeout**: `sqlite3.connect` at `storage.py:750` relies on the
    Python default of 5 seconds. A second process writing (for example a CLI command
    while the server runs) can fail with `database is locked` instead of waiting longer.
