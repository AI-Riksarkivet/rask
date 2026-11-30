# LH-624 (#873): the design of events owed

Written 2026-11-29, before any code, from a map of every place the catalog owes an event today. Decided in ADR 0230 §7
and ADR 0231. This note is the row's working design; what it settles is recorded in ADR 0230's amendment when the row
closes.

## What existed before this row

Three mechanisms, each on the object store:

- **Two outboxes** on the object store, one for control events and one for lineage's. An event is staged after its
  change, published, then dropped; a stage that fails degrades to a plain publish. A relay drains each.
- **Announcement intents** (ADR 0205). About 25 doors file an intent before their change, with evidence a finish can
  judge the change by. Maintenance's hourly audit calls the catalog's finish door, which sends what landed.
- **About 35 control emits with neither**: sent after the change, lost if the process dies in between.

A data commit's announcement has a fourth backstop, the commit reconciler, which this row does not change.

## The table

`rask.events_owed`, one row per event:

| Column | Meaning |
| --- | --- |
| `event_id` (text, `COLLATE "C"`, primary key) | The envelope's id: the message id the stream deduplicates on. |
| `seq` (bigint identity) | Order of writing; the relay's read order. |
| `topic` (text, checked) | `control` or `lineage`. |
| `body` (text) | The signed envelope exactly as it is published. Text, never `jsonb`: a signature covers bytes. |
| `state` (text, checked) | `intended`, `owed`, `sent`, `refused`. |
| `filing` (uuid, null) | Groups the events one door filed for one change. |
| `evidence` (jsonb, null) | What a judge reads to tell whether an `intended` change landed. |
| `owed_at`, `settled_at` (timestamptz) | When it was written; when it was sent or refused. |
| `refusal` (text, null) | Why the bus refused it for good. |

Indexes: the primary key; a partial index on `seq` where `state = 'owed'`; one on `owed_at` where `state = 'intended'`;
one on `seq` where `state = 'refused'` (the refused events door pages by it); one on `settled_at` where `state = 'sent'`
(the prune). Each matches its reader's predicate exactly. Only the catalog's role holds a grant on the table.

## Three kinds of change

1. **The change is a row** (principals, roles, contracts, maintenance policies, projects, warehouses). The event is
   inserted `owed` in the same transaction. The change and its event commit together or not at all: an event that cannot
   be written (the key unresolved past the signing gate, an event its model refuses) fails the transaction.
2. **The change is in OpenFGA or the object store and the door can be judged** (every door that filed an announcement
   intent on the object store). A declared grant is of this kind: its ledger row is written before its tuple, and the
   event announces the tuple. The door inserts its events `intended`, with evidence, and commits before the change. After
   the change it marks them `owed`. A door that dies in between leaves `intended` rows; the relay judges each past its
   lease by its evidence and marks it `owed` or deletes it. A door whose change is also a row (an offboarding, a role's
   end, a project's create and delete, a warehouse's delete) marks its filed event owed inside that change's transaction,
   with the content the change actually had (a warehouse delete's counts), under the filed id.
3. **The change is in OpenFGA or the object store and the door files nothing today** (tags, branches, labels, protection,
   erasure, a data commit). The event is inserted `owed` right after the change. A death between the change and the
   insert loses the event. With the database away the door publishes the event once and holds no copy of it. Each of
   these joins kind 1 when its record becomes a row (#867 to #872); a data commit keeps the commit reconciler.

## Sending

- **The door sends at once.** After its transaction commits, the door publishes the row and marks it `sent`. A failure
  here is not an error of the request: the row stays `owed`.
- **The relay is the backstop**, one catalog timer (`catalog-events-relay`), run by one replica a window, rendered
  whatever `controlEmit` says. It judges `intended` rows past their lease, at most 200 filings a tick and resuming past
  the last one it read, so a filing it leaves holds back none behind it; then it publishes what that marked owed and the
  `owed` rows older than a few seconds in `seq` order, and marks each. It logs a tick only when the tick did something. It holds no transaction across a bus call. A row is never chosen by a cursor, so a row that commits late is
  not skipped: the relay reads by state.
- **The relay claims no row.** It reads rows by state and marks each after its publish, and holds no row lock while it
  publishes, because no transaction is held across a bus call (ADR 0230 §10). One replica runs the relay a window, a
  door has usually sent its own row first, and a publish repeated under a row's id is one message to the stream.
- **A lane stops alone.** Where a row's publish or check cannot be answered now (its topic's stream away, the keys its
  rows verify against unreadable), the relay leaves that lane's rows owed for the next pass and goes on with the other
  lane's: a lineage stream that refuses publishes holds back no control event.
- **Twice is harmless.** The publish carries the row's `event_id` as its message id, and the stream stores one message
  an id within its duplicate window (120 s). The relay runs every few seconds, so a resend falls inside it while the
  database answers. A sent row whose mark the database did not take, while the database stays away longer than the
  window, is published again outside it: a reader keys on `event_id`.
- **One id, one row, one body.** A write under an id a row holds keeps that row, and what any door or the relay
  publishes under the id is the row's own body.
- **No order per object.** An event whose door publish failed is relayed after a later event that published at once,
  so a reader orders an object's events by their own content, not by arrival.
- **Signed when written.** The body is signed with the catalog's key when the row is written, and the door and the
  relay publish the stored envelope through one function. A row cannot be turned into a signed event by whoever can
  insert one.
- **Refused for good.** An event the bus can never take (too large, a body that does not verify as the catalog's own
  signed control or lineage event, or an id the stream holds for another event) is marked `refused` with the reason, kept, counted and listed, and the pass goes on.
- **Sent rows are kept** for a set number of days, then pruned by the same timer.

## Doors and signals

- `GET /management/v1/events-owed/refused` lists refused rows; `POST .../{event_id}/retry` marks one `owed` again;
  `DELETE .../{event_id}` ends one an operator will not send. They ask the estate rungs the parked-event doors ask.
- The finish door and maintenance's call to it go: the relay does that work inside the catalog.
- Gauges: rows `owed`, the oldest one's age, the oldest `intended` row's age, rows `refused`. One alert pages on the
  oldest owed row (critical, as the row's issue asks that an alert page on it); one warns on a refused row; one warns on
  an `intended` row standing past 30 minutes (`CatalogEventsIntendedPastLease`); one warns on a filing deleted unread
  (`CatalogEventsFilingDeletedUnread`, one is enough). Counters carry the filings the relay
  left (`catalog.events_owed.filings_left`, by `at_work` or `failed`) and deleted unread
  (`catalog.events_owed.filings_unreadable`).

## What this row does not do

- It does not make a data commit and its event atomic: a Lance commit is the object store's (ADR 0230 §3).
- It does not move maintenance's own emits, which stay on the lineage outbox until #881 and #874.
- It does not change who reads events, or any event's content: `docs/COMMIT-EVENTS.md` holds as written.

## Order of work

1. The table, the sending seam, the relay, the refused doors and the signals; kind 1 doors made atomic; the control
   outbox and its relay deleted.
2. Kind 2: announcement intents become `intended` rows; the object-store intents, the finish door and maintenance's
   call deleted.
3. The lineage lane: the catalog's commit announcements and lifecycle markers go through rows; the catalog stops
   staging to the lineage outbox.

Each is deployed and read back before the next.

## Change 2 as built

- **What a row files.** The `evidence` column holds an `announcement_intents.Filed`: the door, the object its change is
  made on (`target`), what makes it one event with another filing's (`identity`), the evidence the judge reads, and, for
  a retiring table's `Unregistered` evidence, the store's clock read as the door filed, which a trash record the store
  stamped since is ordered against (the store's clock on both sides, never the database's).
- **One change, one event across requests.** A door reads the rows standing `intended` on its object first. Settle
  first, then file: each filing there past its lease is judged and settled (marked owed and sent, or deleted) before
  the door writes a row, so a row it files never meets one a dead door left. It files an announcement of the same
  identity under the earlier row's id (a marker at the earlier `eventTime`, which its id derives from). On a conflict
  with a row still `intended` (its door inside its lease) the door's write makes the row its own: its filing id, its
  evidence, its body, and `owed_at = now()`, a lease of its own, so the relay judges it on this door's clock. On a
  conflict with a row `owed`, `sent` or `refused` it writes nothing: that event is owed already. Marking owed is by
  event id and state, so whichever of two doors makes the change first marks the one row owed; a filing's exit
  deletes only rows that still carry its own filing id and whose send the door never tried, so a door still alive
  cannot delete a row a retry took over, and a row whose mark failed stays for the relay to judge.
- **The lineage lane's lifecycle markers ride the filing in this change**, rows of topic `lineage` beside the control
  event, published by the door through the process's `OwedPublisher` (`catalog.services.owed_publisher`) and by the relay, which verifies each as the
  catalog's own signed lineage event. A data commit's announcement and the reconciler's stay on the lineage outbox until
  change 3.
- **A marker the catalog would send unsigned is never filed.** Where the catalog signs, a marker naming no author goes
  out unsigned, as it always did, once its change is made; the relay publishes only a row it verifies as the catalog's
  own, so no such marker becomes a row (`lineage_emit.UnsignedMarkerError`).
- **The relay's period is positive.** With no relay a stopped door's filing is never judged, its announcement never
  sent, and a trash release on its object refused for good, so the catalog refuses a period of 0 at its start.
- **The filing's transaction is not the request's commit** (`Database.filing()`): it applies nothing of the change, so a
  request deadline passing after it still answers 503, and an unknown commit outcome is the outage.
- **No new index.** The door's marks and the relay's reads of a filing filter on `state = 'intended'`, which the partial
  index on `owed_at` already serves; intended rows are only those of doors in flight or stopped.
- **Properties this keeps or states.** (a) A door still at work past the lease when the relay judges its change
  landed has its event sent with the content it planned, not what it finally did, as a finish sent it. (b) A marker or
  control event that cannot be signed refuses the change before it is made (503 code 17), where it was withheld after
  the change. (c) `CatalogEventsIntendedPastLease` can warn for a healthy cascade that runs past about 40 minutes, since
  its filing stands intended while it works and the relay leaves a drop's filing while its fence stands.
- **Deleted:** `_announcement_intents/` (not read; `docs/OPERATORS.md` says what an upgrade leaves there), the finish door
  and its audit action, maintenance's call to it, and the two filing alerts, replaced by `CatalogEventsIntendedPastLease`
  and `CatalogEventsFilingDeletedUnread`.

## Change 3 as built

- **A write's announcement is a row of kind 3.** `catalog.services.owed_lineage.BusEmitter` (outside
  `catalog.core.lineage_emit`, since it reaches the database, which the catalog's layers keep out of `core`) signs each
  announcement and hands it to `OwedPublisher.owe` (`catalog.services.owed_publisher`, the process's one publisher,
  which the control emitter shares): the row is written `owed` in a transaction of its own right after the Lance
  commit, published, and marked `sent`. Every caller of `lineage_deps.emit_measured_write` (create, insert, merge,
  update, delete, the column and metadata doors, restore, drop index, `version/create`) and the create door's own emit
  reach it the same way, each awaited on the event loop after its commit and after any transaction of the request has
  closed; no announce runs on a request thread, so no thread-run path writes a row.
- **The commit reconcile announces by the row's state**, on a path of its own (`seal_write_event`, then
  `OwedPublisher.reannounce`). The row's `event_id` is the envelope id the bus deduplicates on, and a versioned
  announcement's run id is derived from its commit, so the reconcile's event and the door's are one id. No row: one is
  written owed and published, as a door does, counted and audited as re-announced once the bus took it, and left to the
  relay as any row owed, uncounted, where it did not. A row owed: the relay sends it, and the reconcile neither
  publishes, counts, logs nor audits it. A row sent, whose commit the feed lacks
  all the same (a stream purged or recreated, its limits hit, a delivery parked): its stored body is published again,
  which the stream stores again outside its duplicate window and lineage records once by its key, counted and audited as
  re-announced only once the bus took it and counted unreadable otherwise. A row refused: nothing is published; it is
  counted on `catalog.commit_reconcile.refused` and never audited as announced.
- **Never fails the door.** A row the database will not write (it does not answer, it refuses the statement, or the
  request is past its deadline and its commit mark is closed) leaves the event published once with no row behind it
  (`OwedPublisher.direct`), logged `event_not_owed` with its traceback (WARNING for an outage, ERROR for any other
  failure) and counted under `reason="no_row"` on both lanes whichever way the publish went;
  `CatalogEventsSentWithoutRow` warns on one in the last 30 minutes. A failure building the envelope after the commit
  is withheld, logged `lineage_emit_unbuilt` at ERROR with its traceback and counted under `reason="unbuilt"`, never
  raised. A filed marker the bus did not take is counted on the lineage lane as one a row holds, as a commit's is.
- **One publish path, one verify.** A door, the relay and the reconcile publish a row through `publish_owed`; the relay
  verifies a commit's announcement with change 2's lineage check (`events_relay._verifier`).
- **Trace.** Every lineage envelope the catalog seals carries the trace it was sealed under (`under_current_trace`), a
  lifecycle marker's included, so a relayed copy publishes in the trace of the request that made it.
- **Properties.**
  (a) An announcement the catalog sends unsigned by design (a write nobody authenticated, on an estate that signs and
  runs authentication off) is published once by its door with no row, and the reconcile never announces such a version
  again (its seal refuses, `UnsignedMarkerError`): one lost while the bus is away stays lost.
  (b) With the database and the bus both away after a commit, the event is published once and not taken, and no row holds
  it: it waits for the commit reconcile, its grace (`catalog.commitReconcile.graceSeconds`, 600 s) plus up to a period
  (600 s), where the object-store outbox delivered it within lineage's relay period (30 s).
  (c) A table's announcements reach the bus in commit order only for writes made one after another while the bus takes
  each door's publish: two requests committing at once publish in whichever order they finish, and a row the relay or
  the reconcile sends arrives after events of later commits. A reader orders a table's writes by `rask_lance.version`
  (`docs/COMMIT-EVENTS.md` § Delivery).
- **Cost on the write path**, measured 2026-11-30 on the suite's Postgres (16, TLS, one pooled connection) and a moto
  S3 server, 50 announcements of an insert each after 5 warm-ups, the bus a `BusDouble`, on a host at load ~52 on 20
  cores: the object-store outbox (stage, publish, drop) took a median of 17.6 to 18.2 ms (p90 26 to 28 ms) over three
  runs; the row (insert, publish, update) 4.9 to 5.2 ms (p90 6.8 to 7.6 ms). The row path is cheaper here; moto is a
  Python server, so the outbox's absolute cost against RustFS or a platform S3 was not measured (a scratch harness
  timing `outbox.publish_with_outbox` against `OwedPublisher.owe` on one unsigned insert envelope, not kept in the
  repository).
- **Deleted:** the catalog's `LANCE_LINEAGE_OUTBOX_URI` (setting, chart env and its doc), its use of
  `outbox.publish_with_outbox`, `outbox_metrics` and `outbox.left_staged`. `lakehouse.events.outbox`, `_lineage_outbox`,
  `services.lineage.outbox.enabled`, lineage's relay and maintenance's staging stay until #881 and #874; the outbox
  alerts and runbook name maintenance as the one producer staging there.

## Checked against the Postgres references

- **Indexing:** partial-index predicates equal the readers' filters; key text compares by code point; no GIN for scalar
  equality.
- **Connections:** no transaction is held across a bus call; the pools' `idle_in_transaction_session_timeout` and
  `statement_timeout` cover the new statements; no second connection is taken inside a transaction. A data commit's
  announcement takes the pool three times, one after another (its project's read, the row's insert, its mark), where
  the insert door took it once at most before. Measured 2026-11-30 through the real app on the suite's Postgres (16,
  TLS), a `dir` namespace on local disk and a `BusDouble`, 16 threads inserting into 16 tables to 200 commits, acquire
  timeout 5 s, host load ~50 on 20 cores, each case run twice: at pool size 4, p50 379 ms and p95 458 to 530 ms, 649
  waits for a connection and no timeout, no announcement fell back to `no_row`; the same with the row write replaced by
  a direct publish, p50 260 to 270 ms, p95 303 to 316 ms; emission off, p50 245 ms, p95 287 to 295 ms. The rows moved
  the p50 by about 110 ms at size 4, twenty times the row step's own cost: the writes queue for four connections. At
  size 16 the p50 was 310 ms (p95 374 ms) and at size 20 300 to 303 ms (p95 428 to 493 ms, noisy at that load). So
  the chart derives the pool's size: `postgres.catalog.pool.size` 0 (the default) renders
  `catalog.maxConcurrentWrites` + 4, 20 at the defaults, a connection for each write admitted at once (each holds at
  most one at a time) and four for the doors that only read and the catalog's timers; a size git sets wins. The server's
  connection limit grows by 16 a catalog replica at the defaults (`docs/OPERATORS.md`).
  Against the base (b0e95a636, the object-store outbox: stage, publish, drop, on a moto S3 server), measured 2026-11-30
  with the same harness, same Postgres and host, three rounds back to back, each round the base at pool 4, then this
  change at pool 4 and at pool 20 (host load per run in brackets): base p50 858 / 748 / 533 ms, p95 1297 / 1066 / 815 ms
  (60 / 66 / 50); this change at pool 4 p50 441 / 402 / 267 ms, p95 536 / 472 / 362 ms (63 / 63 / 43); at pool 20 p50
  381 / 236 / 225 ms, p95 534 / 398 / 371 ms (64 / 59 / 42). Every run 200 commits answered 200, 216 events on the
  bus, no pool timeout, no failed stage and nothing left in the outbox. Round by round, a commit's request at pool 4
  took about half the base's p50 and 40 to 45 % of its p95; moto is a Python server, so the base's outbox cost against
  RustFS or a platform S3 is lower than here and was not measured.
- **Query performance:** the relay's read is bounded by `LIMIT` and an index on its predicate; sent rows are pruned so
  the table stays small.
