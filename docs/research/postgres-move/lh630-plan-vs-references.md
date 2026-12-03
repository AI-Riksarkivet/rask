# LH-630 as planned, against Lakekeeper and Polaris

On 2026-12-03 I compared the three changes `docs/research/postgres-move/lh630-design.md` plans for #881 with how
Lakekeeper and Apache Polaris do the same things in their source. I read rask at `5a6d2c7cf` (branch `lh630-change1`,
with its uncommitted work left as it was). The references, each read at its main:

- Lakekeeper (`lakekeeper/lakekeeper` @ `9d9b6778454733f5191b518107c04fecc554d0c9`, 2026-12-02).
- Lakekeeper's UI: `lakekeeper/console` @ `4d1c7189d6971bb132253efb5f43f1da6b4483fd` (2026-11-27), whose table page
  renders components from `lakekeeper/console-components` @ `e76b73379b8397fb4331fce275044c0b3e7e26d7` (2026-11-30;
  the console pins `#v0.36.0`, `package.json:29`, and I read main).
- Apache Polaris (`apache/polaris` @ `53b08d76fc87c7b3f6a089bdb5bd0f00742ca8ce`, 2026-12-02), and its console in
  `apache/polaris-tools` @ `7dab9f2e0d201b372c0f1c52164cfcc67cad6b60` (2026-11-29).

`lh628-built-vs-references.md` and `lh629-built-vs-references.md` read Lakekeeper at `1141d285` and Polaris at
`f0379a09`/`07c03dc`. I do not repeat what they settled; where this note cites a file they cited, the line numbers are at
the commits above. Corrections to them are in § Corrections.

Abbreviations:

- `LK` = Lakekeeper `crates/lakekeeper/src`; `LKP` = `crates/lakekeeper-storage-postgres`; `LKN` =
  `crates/lakekeeper-events-nats/src`; `LKK` = `crates/lakekeeper-events-kafka/src/lib.rs`; `LKD` = `docs/docs`.
- `LKC` = `lakekeeper/console` `src/pages/warehouse/[id].namespace.[nsid].table.[tid].vue`; `LKCC` =
  `lakekeeper/console-components/src/components`.
- `PS` = Polaris `runtime/service/src/main/java/org/apache/polaris/service`; `PC` = Polaris
  `polaris-core/src/main/java/org/apache/polaris/core`; `PT` = `polaris-tools/console/src`.
- `design` = `docs/research/postgres-move/lh630-design.md`; `emit` =
  `services/maintenance/src/maintenance/core/lineage_emit.py`; `ob` = `packages/lakehouse/src/lakehouse/events/outbox.py`.

## Change 1: the feed made cheap and bounded

### 1. Lakekeeper's event path, end to end

| | |
|---|---|
| **Lakekeeper** | **Where events are made.** Every handler hands a typed event to an in-process `EventDispatcher`, which calls every registered `EventListener` concurrently and logs a listener's error (`LK/service/events/dispatch.rs:56-89`). The trait has some 50 hooks (`dispatch.rs:164-448`): tabular create, register, commit, drop, rename, load and undrop; namespace create, drop, move, properties and protection; project and warehouse create, delete, rename, storage, protection and task-queue config; role, user, tag, grant and authorization decisions. A commit's hook is awaited in the request after the database commit (`LK/server/tables.rs:1520-1530`); create, register, drop and rename are spawned (`LK/service/events/types/namespace.rs:330-356`, `types/table.rs:104-133`). **Which reach a client.** Only the CloudEvents publisher listener leaves the process, and it implements 14 hooks, all tabular: `updateTable`, `dropTable`, `registerTable`, `createTable`, `renameTable`, `createView`, `registerView`, `updateView`, `dropView`, `renameView`, `createGenericTable`, `dropGenericTable`, `renameGenericTable`, `undropTabulars` (`LK/service/events/publisher.rs:112-560`). Namespace, warehouse, project, role, user, tag and grant changes have no CloudEvent; the other listeners are in-process caches (`LK/service/catalog_store/{role,warehouse,user,namespace}_cache.rs`) and the audit log, whose one built-in sink is a log line (`LK/service/events/backends/audit/sink.rs:59-81`, `:122-138`). **The channel.** A bounded `mpsc` of 1,000 (`LK/serve.rs:257`), `send_timeout` 50 ms (`publisher.rs:576-578`, `:591-614`): when full past 50 ms the event is dropped with a warning; for a commit that wait is inside the request. One background task builds each CloudEvent and publishes to every sink concurrently, logging a sink's error (`publisher.rs:654-726`). The publisher is not registered at all when no sink is configured (`LK/serve.rs:553-566`). **Sinks.** NATS: a core `client.publish` on one subject from `LAKEKEEPER__NATS_TOPIC`, not JetStream, no acknowledgement (`LKN/lib.rs:21-32`, `:79-85`). Kafka: one topic from `LAKEKEEPER__KAFKA_TOPIC`, key `tabular-id`, a 1 s queue timeout, `acks` left to the operator's librdkafka map (`LKK:28-54`, `:118-150`). Log: `LAKEKEEPER__LOG_CLOUDEVENTS=true` (`publisher.rs:97-110`). Config: `LKD/configuration.md:196-257`. **Scoping.** One subject or topic for the whole deployment; the warehouse is only an extension attribute (`publisher.rs:683-696`). **Signing.** None. **A read door.** None: no management route names events, changes or audit (`LK/api/management/mod.rs:4545-4962`). **What a consumer does.** Subscribe to the broker with a broker credential and read everything; the docs say no more than "Lakekeeper can publish change events to NATS" (`LKD/configuration.md:196`). |
| **Polaris** | Typed events to listeners on a local Vert.x bus (`PS/events/PolarisServiceBusEventDispatcher.java`), 149 event types (`PS/events/PolarisEventType.java`), including task attempts and rate limiting (`:198-202`). Sinks: Kafka, CloudWatch, OpenTelemetry and its own `events` table (lh629 §1). No read door. |
| **rask (plan)** | The catalog serves `GET /management/v1/commit-events`, read from the commit topic's JetStream stream by sequence, each event verified and judged per table (`design:7-43`). |

**Verdict: different on purpose** (ADR 0231 Decision 3, ADR 0190), as lh629 §1 found. Deeper here: Lakekeeper's
outward events cover tabular changes only, and a commit's enqueue is on the request path with a 50 ms bound. rask's
feed also carries every DDL change as a dataset event and governance on the control topic.

### 2. Batched read, verification cache, filter first (`design` items 1-3)

| | |
|---|---|
| **Lakekeeper** | None. The catalog has no read path for events (point 1); a NATS subscriber gets pushed messages and a Kafka consumer fetches in batches by its client's settings, outside Lakekeeper. Nothing is signed, so nothing is verified or cached. |
| **Polaris** | None, for the same reasons (lh629 §1, §6). |
| **rask (plan)** | One batched direct get a page (`$JS.API.DIRECT.GET.<stream>` with `batch`); a verdict cache by event id and signature digest, bounded at 10,000; the `table`/`namespace` filter before verification and OpenFGA (`design:14-28`). |

**Verdict: rask does more than either reference.** Neither has a catalog-side read of events to make cheap. The
batched read is NATS's own API, and the filter-first and cache change no answer, only its cost.

### 3. A concurrency limit with 429 (`design` item 4)

| | |
|---|---|
| **Lakekeeper** | No rate limit, concurrency limit or load shed on any route. The router applies a body limit of 32 MiB and a request timeout of 30 s answered `408` (`LK/api/router.rs:252-253`, `:300-303`; `LK/config.rs:1751-1752`), a read-only gate answering `503` with `Retry-After: 60` during maintenance mode (`LK/api/maintenance.rs:31-40`, `:150-176`), and admission gates that answer `503` with a gate-chosen `Retry-After` when an upstream is unreachable (`LK/service/admission.rs:96-117`). Reads and writes get separate Postgres pools (10 and 5 by default) and may point at a read replica (`crates/lakekeeper-bin/src/serve.rs:144-156`; `LKP/src/config.rs:17-57`; `LKD/configuration.md:60-69`): a request waits for a connection, it is not refused. The one semaphore that bounds work is on bulk deletes per storage endpoint, and it waits (`crates/io/src/delete_limit.rs:1-26`, `:84-110`). No `429` is produced anywhere outside storage clients' error mapping. |
| **Polaris** | A pre-matching request filter answers `429` `TooManyRequestsException` when a per-realm token bucket is empty (`PS/ratelimiter/RateLimiterFilter.java:42-90`; `RealmTokenBucketRateLimiter.java:50-53`; `DefaultTokenBucketFactory.java:40-47`), dispatching `BEFORE_LIMIT_REQUEST_RATE`. It is off by default (`runtime/defaults/src/main/resources/application.properties:227-229`, `type=no-op`, 9,999 requests a second when on), per process, for every route alike, and sends no `Retry-After`. |
| **rask (plan)** | A seat limit of the feed's own in the catalog's load shed, `catalog.commitFeed.maxConcurrentPages` (default 4), separate from bulk writes' seats; past it `429` with `Retry-After`, counted (`design:29-30`). |

**Verdict: the same answer as Polaris, different on purpose in scope.** Polaris refuses with `429` from a filter;
rask's seat is per door (the feed alone), so writes are never refused for a feed burst, and it adds `Retry-After`.
Lakekeeper bounds nothing and, where it separates reads from writes, does so by connection pool and replica, which
waits instead of refusing. ADR 0231's Consequences ask that the feed's reads "scale apart" from the write path; a seat
bounds the feed's share of a replica, and Lakekeeper's read pool is the nearest reference form of the same idea.

### 4. Per-table judging of a history read

| | |
|---|---|
| **Lakekeeper** | No event is judged (point 1). The one history Lakekeeper serves through the catalog is a table's task log: `POST /management/v1/warehouse/{id}/task/list` and `GET .../task/by-id/{task_id}` (`LK/api/endpoints.rs:356-362`), each judged per entity by `GetTasks` on the table, view or generic table, or `GetAllTasks` on the warehouse (`LK/api/management/v1/tasks.rs:50-82`, `:690-757`). |
| **Polaris** | None. |
| **rask (plan)** | Every event judged per table at the read, unchanged from LH-629; the filter now runs first (`design:27-28`). |

**Verdict: the same rule as Lakekeeper's task history.** Lakekeeper judges each task by the entity it names, which is
rask's per-table rule applied to a different history. lh629 did not cite this door.

## Change 2: no lineage service; maintenance's own events

### 5. Lineage and provenance in the reference

| | |
|---|---|
| **Lakekeeper** | None. `grep -rniI 'lineage\|openlineage\|provenance'` over the whole tree (crates, docs, changelog) finds no lineage code. "Provenance" means where a grant or a role came from (`LK/service/authz/grant.rs:291`; `LKP/migrations/20260720000000_tags.sql:8`); "Row lineage" in the UI is Iceberg v3's `next-row-id` (`LKCC/ContentDetailsPanel.vue:436-446`). The docs send lineage to outside tools fed by events: "Event listeners / cloud-event sinks keep external systems in step with the catalog without polling — feeding data-discovery and lineage tools" (`LKD/customize.md:53`), and list "running data-quality or lineage scans" among uses of a custom task queue (`LKD/customize.md:52`). |
| **Polaris** | Building it into the catalog. Lineage read and ingest privileges exist, and "Lineage is a property of the entity it describes rather than a separate child entity, so these privileges ride the entity's existing grants" (`docs/managing-security/access-control.md:249-272`). `TABLE_READ_LINEAGE` is implied by `TABLE_READ_PROPERTIES`, `TABLE_READ_DATA` and the write and manage privileges (`PC/auth/PolarisAuthorizerImpl.java:830-846`). The query throws "not implemented yet" (`extensions/lineage/.../DefaultPolarisLineageHandler.java:37`, `:43`); the intake discards every event, "Persistence, dataset resolution, and downstream forwarding will land in follow-up PRs" (`extensions/openlineage/.../NoOpOpenLineageIngestProvider.java:23-34`). |
| **rask (plan)** | The lineage service and the provenance namespace go; the catalog keeps provenance rows and answers lineage (ADR 0231; `design:45-64`). |

**Verdict: the same direction as Polaris, different on purpose from Lakekeeper.** Polaris is putting lineage in the
catalog under the entity's grants; rask has done so. Lakekeeper leaves lineage to an outside tool fed by its events,
which ADR 0231 Decision 4 keeps for a client's graph; it states no reason against a catalog that also keeps the record.

### 6. The background task system, and what a task's run leaves behind

| | |
|---|---|
| **Lakekeeper** | **Tables.** `task` (pending and running) and `task_log` (one row per finished attempt: status `success`, `failed` or `cancelled`, message, started, duration, entity) in the catalog's own Postgres (`LKP/migrations/20250523101407_tasks_store_their_state.sql:1-80`). **Queues (open source).** `soft_deletion` (expire a soft-deleted tabular), `tabular_purge` (delete its files), `task_log_cleanup` (`LK/service/tasks/tabular_expiration_queue.rs:22-31`; `tabular_purge_queue.rs:20`; `task_log_cleanup_queue.rs:26`). Expire snapshots, optimize and remove orphan files are Lakekeeper Plus (`LKD/table-maintenance.md:17-147`; `LKD/optimize.md:1-5`). **Claiming.** Workers in any process poll; a pick locks the oldest due row per queue with `FOR UPDATE OF t SKIP LOCKED LIMIT 1` (`LKP/src/tasks.rs:639-664`), and a heartbeat that stops lets another worker take it. **Retries.** Ten attempts by default, backoff 30 s doubling to 1 h, a queue may decide otherwise (`LK/service/tasks/mod.rs:55-58`, `:89-137`). **Outcome.** `record_success` / `record_failure` move the row from `task` to `task_log` (`LKP/src/tasks.rs:1010-1040`), retrying the write five times a second apart, then logging it as an error (`LK/service/tasks/mod.rs:1472-1600`); where the work is a database change, the outcome is written in the same transaction (`tabular_expiration_queue.rs:319-327`). `task_log` rows are kept 90 days by default (`task_log_cleanup_queue.rs:39-40`). **Read.** The task endpoints (point 4) and a table's **tasks** tab (`LKC:89`, `:161-167`; `LKCC/TaskManager.vue:688-695`, `:847-852`). Optimize's own docs: "Each run writes one line per step to the task log of the table ... You find the runs on the table's **Tasks** tab in the Lakekeeper UI, or with the task endpoints of the management API" (`LKD/optimize.md:91-97`). **Events.** No task emits any event: `tabular_expiration_queue.rs`, `tabular_purge_queue.rs` and `task_log_cleanup_queue.rs` call no dispatcher, and no `TaskEvent` type exists (`LK/service/events/types/`). The expiry's final drop of a soft-deleted table removes it from the catalog and from the authorizer with no `dropTable` event; the event was sent at the soft drop (`tabular_expiration_queue.rs:240-327`). |
| **Polaris** | Tasks are metastore entities, retried in process up to three attempts with a growing delay (`PS/task/TaskExecutorImpl.java:176-215`) and re-leased later by `loadTasks` (`PC/persistence/PolarisMetaStoreManager.java:374`). Each attempt dispatches `BEFORE_ATTEMPT_TASK` and `AFTER_ATTEMPT_TASK` with `TASK_SUCCESS` to the listeners, at most once like every Polaris event (`TaskExecutorImpl.java:233-241`, `:325-335`); the table listener may store them as realm events (`PS/events/listeners/PolarisPersistenceEventListener.java:81-98`), and nothing reads that table back (lh629). |
| **rask (plan)** | Maintenance's run reports (`expire_versions` COMPLETE or FAIL) are staged on the object store, published, and dropped on ack (`emit:334-361`; `ob:366`); with lineage gone, maintenance's hourly audit republishes what is staged (`design:49-56`). |

**Verdict: different from both.** Lakekeeper records a maintenance run as a row in the catalog's database and serves it
per table; it sends no event. Polaris sends a best-effort event and may store it unread. Neither resends a lost one.

### 7. The delivery guarantee of any event, and what repairs a loss

| | |
|---|---|
| **Lakekeeper** | At most once for every event and record. Besides point 1: "**Delivery is best-effort.** Records are written after the commit. If a listener fails, or the process stops between commit and dispatch, the record is lost; the failure is logged and not retried. ... do not treat these records as the authoritative list of changes" (`LKD/logging.md:789`); for current state, "call `GET .../grants`" (`LKD/logging.md:787`). Nothing stores an unsent event; nothing repairs one. |
| **Polaris** | At most once (lh629 §3); a task's outcome event likewise. |
| **rask (plan)** | Catalog events at least once (rows owed, relay, reconciler; unchanged). Maintenance's run reports: at least once from the stage onward, repaired within an hour (`design:49-56`). Maintenance's purge announcements (`table_purged`, `namespace_purged`) stay best effort with no stage and no retry (`packages/lakehouse/src/lakehouse/events/control_emit.py:1-35`; `services/maintenance/src/maintenance/services/purge.py:886-900`). |

**Verdict: rask does more than either reference** for the catalog's events (lh629 §3). For maintenance, the plan keeps
the lower-value report durable while the irreversible purge's event is not; see point 8 and Notes.

### 8. Should maintenance resend its own failed events? (point e)

**Who consumes them once lineage is gone.** Inside the lakehouse, nothing acts on them. Maintenance's arrival lane
acknowledges `expire_versions` untouched (`services/maintenance/src/maintenance/services/arrival.py:15-18`, `:74-77`).
The catalog's provenance records only the catalog's own commits (ADR 0231 Decision 1), and its reconciler covers Lance
versions, which an expiry does not make, so `ob:14-17` ("closed by the version log") does not hold for these events
(inferred). ADR 0230 §7's reasons for "not best effort", "provenance is built from them, maintenance is driven by them",
apply to neither. What remains: the commit feed serves them to any follower allowed the table (`docs/COMMIT-EVENTS.md:301-302`),
and the console lists them as ordinary feed rows by `rask_lance.operation` (`frontend/console/src/lib/api/commit-feed.ts:30`,
`:106`); a client outside the lakehouse may read them (not confirmed, below). The reclamation itself is already recorded
on `lance.audit` (`services/maintenance/src/maintenance/services/table_pass.py:663-683`), and failures page through
`MaintenanceDatasetsFailing` (`deploy/alerting/rules.yml:1143`).

**What Lakekeeper would do.** Record the run's outcome as a row of its task log in the catalog's database, in the
work's own transaction where it can (`tabular_expiration_queue.rs:319-327`) and otherwise retried five times then logged
(`LK/service/tasks/mod.rs:1550-1600`), serve it per table through the task endpoints and the Tasks tab, and send no
event at all (point 6). If an operator wanted it as an event, a listener would get it best effort and lose it on
failure (point 7). Polaris would dispatch `AFTER_ATTEMPT_TASK` best effort.

| Option | Closest reference | GitOps | Cloud native | Lance-ns/table-idiomatic | Zero trust | Failure it leaves |
|---|---|---|---|---|---|---|
| **(i)** maintenance drains its own object-store outbox hourly (the plan) | none: no reference stages or resends an event | strains ADR 0231's own claim "no state outside the catalog's database and the bus" (ADR 0231 § four facts): JSON objects under the control root | meets | strains: a side store of envelopes on the object store, neither a Lance table nor a catalog row | meets (store policy and bus grant unchanged) | Crash between the expiry and the stage loses the report, with nothing to find it; up to an hour late; keeps `outbox.py` (455 lines), its metrics and two alerts for one producer |
| **(ii)** publish best effort; outcome in `lance.audit`, metrics and logs | Polaris (`AFTER_ATTEMPT_TASK`); Lakekeeper's delivery rule (`LKD/logging.md:789`) | meets: one store fewer | meets | meets: no side store | meets: maintenance's store policy loses the outbox prefix | A bus outage at that moment loses the run report for feed followers; counted and paged (`MaintenanceLineageEventsLost`, rewritten), the reclamation still on `lance.audit`. Reads against ADR 0230 §7's sentence "Events are not sent best effort" |
| **(iii)** maintenance reports through a catalog door; the catalog owes the event in `rask.events_owed` | Lakekeeper in its record (a run's outcome as a catalog database row, `task_log`), not in its event | meets | meets | meets | strains: the relay publishes only rows that verify as the catalog's own (ADR 0230 §7 amended), so the catalog would re-sign maintenance's report as itself, or the rule bends; and a door taking another service's run claims is the kind of intake ADR 0231 Decision 4 just removed, though from an authenticated service | A failed door call needs its own retry or stage, which is the problem moved one hop; one new door, a new row kind, and a catalog database write per reclaiming dataset |

**Verdict: the plan (i) is closest to neither reference.** (ii) is what both references do with any event. (iii) is the
only option that resembles Lakekeeper's actual practice, and only in recording the outcome as a catalog row, which
Lakekeeper does instead of an event, not to deliver one.

### 9. The provenance namespace and lineage's parts removed

| | |
|---|---|
| **Lakekeeper** | Nothing to remove: no lineage, no catalog-owned tables of its own beyond its database. |
| **Polaris** | Nothing stored for lineage yet. |
| **rask (plan)** | The provenance namespace, Marquez, lineage's doors, roles and alerts go; old rows dropped by hand on the dev estate through the doors (`design:57-64`). |

**Verdict: the same as both** after the change: no lineage store outside the catalog's own database.

## Change 3: a lineage tab on a table's page

### 10. What the reference's UI shows on a table's page

| | |
|---|---|
| **Lakekeeper** | Tabs: details, schema, preview, versioning, tasks, files, permissions, grants, health (`LKC:84-94`). **versioning** draws the table's own snapshot, branch and tag history as a d3 graph with rollback, fast-forward and branch and tag actions, and a snapshot list that walks parent links from a branch tip (`LKCC/TableVersioning.vue:15-31`, `:258-271`; `LKCC/TableVersioningVisualization.vue:829-835`). **tasks** lists the table's maintenance runs (point 6). No tab or graph shows other tables a table derives from or feeds; no lineage visual in `lakekeeper/console` or `console-components` (grep). |
| **Polaris** | The console's table page is cards with no tabs: table information (`MetadataViewer`), schema, DDL (`PT/pages/TableDetails.tsx:253-286`), and for a generic table its properties (`:175-239`). No history, no lineage. |
| **rask (plan)** | A `lineage` tab beside overview, preview, versions, connect and access (`frontend/console/src/lib/data/TableDetail.svelte:58`): upstream and downstream from the catalog's doors with `lib/flow`, steps labelled by job, run and time, gone tables marked, `via_hidden` as a broken edge, and "incomplete" when `complete` is false (`design:66-71`). |

**Verdict: rask does more than either reference.** Lakekeeper's graph is one table's own history, which rask's
versions tab answers. Neither UI draws cross-table lineage. See Notes for Lakekeeper's tasks tab.

## 11. Anything either reference states against ADR 0231

| | |
|---|---|
| **Lakekeeper** | Nothing stated against a catalog keeping provenance or serving a governed feed. Its stated positions: lineage tools are fed by event sinks (`LKD/customize.md:53`), and events are a best-effort notice, never "the authoritative list of changes" (`LKD/logging.md:789`), with current state read from the catalog's doors. The second agrees with ADR 0231: the catalog's rows are the record, and the feed is a derived read. |
| **Polaris** | Its stated position supports ADR 0231: lineage is "a property of the entity it describes" and rides the entity's grants (`docs/managing-security/access-control.md:258-259`), and a reader of a table's properties may read its lineage (`PC/auth/PolarisAuthorizerImpl.java:836-846`), as rask's `can_get_metadata` rule does (ADR 0231 Consequences). |

**Verdict: no contradiction found.** Neither reference has a catalog-served change feed, and neither says one is wrong.

## Count

- The same: 3 (points 3 in its answer, 4, 9).
- Different on purpose: 3 (points 1, 5, 6).
- rask does more than either reference: 3 (points 2, 7, 10).
- Open, for the owner: 1 (point 8).
- No contradiction: point 11.

**Total: 11 points: 3 the same, 3 different on purpose, 3 where rask does more, 1 open decision, 1 with no
contradiction.**

## Corrections to the earlier notes

- **lh628 § 5 and Notes, Polaris's lineage privilege.** It says Polaris's lineage read "is separate from metadata
  read, where rask reuses `can_get_metadata`", and that this was not weighed. At `53b08d7`, `TABLE_READ_LINEAGE` is
  implied by `TABLE_READ_PROPERTIES` and `TABLE_READ_DATA` (`PC/auth/PolarisAuthorizerImpl.java:830-846`;
  `docs/managing-security/access-control.md:258-269`): anyone who may read a table's properties may read its lineage.
  rask's rule is the same in effect; Polaris's separate privilege exists only so it can also be granted alone, and so a
  view grant never confers table lineage. I did not check whether this map was present at `f0379a09`.
- **lh629 § 1 and ADR 0231 Context, "Lakekeeper emits a CloudEvent per change".** Only tabular changes: 14 hooks, all
  tables, views and generic tables (`LK/service/events/publisher.rs:112-560`). Namespace, warehouse, project, role,
  user, tag and grant changes, and a soft-deleted table's final expiry, reach no broker.
- **lh629 § 1, "No door of the catalog reads events back".** True of events, but Lakekeeper does serve one history per
  table through the catalog, its task log, judged per entity (point 4). lh629 named Unity Catalog's commit API as "the
  one reference read through the catalog".
- **lh629 § 3, thin, not wrong.** A commit's event is enqueued inside the request after the database commit, so a full
  channel adds up to 50 ms to the response before the event is dropped (`LK/server/tables.rs:1520-1530`;
  `publisher.rs:576-614`); create, register, drop and rename are spawned and never delay it.
- **lh628 header, minor.** "Lineage" now also appears in `LKD/concepts.md:70` (lineage tools display table names), and
  `LKD/customize.md:52` names "lineage scans" as a custom task.

## Notes

- **An inconsistency the plan keeps.** Maintenance's purge announcements, "the LAST event an object ever produces"
  (`packages/lakehouse/src/lakehouse/events/control_events.py:72-76`), are best effort with no stage
  (`control_emit.py:12-15`, `:27-29`), while its run reports, which nothing in the lakehouse acts on, keep an outbox and
  a repair. Option (ii) makes the two the same; option (i) keeps the weaker guarantee on the stronger event. The
  catalog already ends a purged record at maintenance's request (`DELETE /management/v1/trash/{kind}/{uuid}`,
  `services/maintenance/src/maintenance/services/credentials.py:477`), so if the owner wants a purge announced at least
  once, the catalog owing `table_purged` from that door is the change with a precedent in rask's own design; it is not
  #881's.
- **Lakekeeper's tasks tab has no counterpart on rask's table page.** A table's maintenance runs are visible in rask
  only on the feed and on `lance.audit`. If a per-table record of runs is wanted, Lakekeeper's form is a catalog row
  served through a governed door. Not asked by #881.
- **Lakekeeper's maintenance runs in the catalog's process and database** (task queues are registered in `LK/serve.rs:583`;
  workers may run in dedicated pods of the same binary, `LKD/table-maintenance.md:67-72`). Recording a run there costs
  nothing; in rask, maintenance is a separate service with its own database role, so any form of (iii) is a new seam.

## Not confirmed, and where I looked

- **Whether any client reads maintenance's `expire_versions` events.** Not in this repository beyond the console's
  generic feed rows (`grep -rn expire_versions` over the tree, `frontend/console/src`). The workbench is a separate
  repository I did not read.
- **Lakekeeper Plus.** Expire snapshots, optimize and remove orphan files are closed source; I read only their docs
  (`LKD/optimize.md`, `LKD/table-maintenance.md`). Whether a Plus run's own Iceberg commit sends an `updateTable`
  CloudEvent I could not see; the docs say its results go to the task log (`LKD/optimize.md:91-97`).
- **`lakekeeper/console-components` at the pinned tag.** The console pins `v0.36.0`; I read main. The tab list is in
  `lakekeeper/console` itself (`LKC:84-94`), which I read at its main.
- **That `ob:14-17` does not cover maintenance.** Inferred: expiry runs Lance's cleanup, which writes no version
  (`emit:18-20` calls the run "versionless"), and the reconciler announces versions. Not run.
- **Polaris task-outcome persistence.** That `AFTER_ATTEMPT_TASK` reaches the `events` table depends on listener
  configuration I did not read; `PolarisPersistenceEventListener.java:81-98` maps `TASK_EXECUTION` to a realm resource.
- **Kafka delivery settings of Lakekeeper.** `acks` and idempotence are the operator's librdkafka map (`LKK:41-54`).
- **rask's live behaviour.** I ran nothing.

## In plain words (one minute)

Lakekeeper pushes a notice of each table change to NATS or Kafka and forgets it: if the notice is lost, nothing
resends it, and its own documentation tells readers not to treat these notices as the record. It has no lineage at all;
it expects an outside lineage tool to listen. It has no limit on how many requests come in. Its maintenance jobs do not
send notices: each job writes a line into a task log table in the catalog's database, which you read per table on a
"tasks" tab. Its table page shows the table's own version history as a graph, never which tables it came from.

Polaris is moving lineage into the catalog itself, readable by anyone who can read the table, which is what rask has
done. It can limit requests with a 429, off by default. Its console shows only a table's schema and metadata.

So: rask's plan for the feed (a cheap read, a seat limit answering 429) and for the lineage tab goes beyond both,
and nothing in either contradicts it. The one place the plan follows neither is maintenance resending its own lost
run reports: no reference resends any lost event, and nothing inside rask acts on these reports any more.

## Recommendation for point e

Take **(ii)**: maintenance publishes its run report once, best effort, signed, counted and paged when lost, and the
object-store outbox, its staging, its metrics and its alerts are deleted in change 2. The reclamation stays recorded on
`lance.audit`, and failures keep paging through `MaintenanceDatasetsFailing`. This is what both references do with every
event, it makes ADR 0231's "no state outside the catalog's database and the bus" true, and it matches how maintenance
already announces purges. It needs the owner's say because ADR 0230 §7 reads "Events are not sent best effort"; the
reasons that sentence gives (provenance built from them, maintenance driven by them) no longer hold for these events,
and the amendment belongs in ADR 0231. If the owner wants a table's maintenance runs readable later, Lakekeeper's form
is a catalog row served per table, not a resent event; that is a row of its own, not #881.

**Decided 2026-12-03.** The owner chose (ii), "Send once, count a loss"; `lh630-design.md` § Change 2 and ADR 0231 carry it,
and ADR 0230 §7 is amended for these events alone. The corrections above are made in `lh628-built-vs-references.md`,
`lh629-built-vs-references.md` and ADR 0231's Context.
