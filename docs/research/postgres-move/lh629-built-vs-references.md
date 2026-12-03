# LH-629 as built, against Lakekeeper, Polaris, Unity Catalog and Gravitino

On 2026-12-01 I compared what #880 (LH-629) built with how four other catalogs expose change events in their source.
The build is the commit feed as a catalog door (`GET /management/v1/commit-events`), read from the commit topic's
stream by sequence and judged per event at the read, and the commit reconciler deciding from `rask.provenance`. I read
rask `main` at `6e881b0e7`; the row's code is in `222c79e15` and `17734e3b9`. The references, each read at its main:

- Lakekeeper (`lakekeeper/lakekeeper` @ `1141d285c71a0c8b3807067c75bdaec610d24f80`).
- Apache Polaris (`apache/polaris` @ `07c03dcf8c5a3a0f8eb9ce6f121fa43fc09f3faf`).
- Where those two have nothing: Unity Catalog OSS (`unitycatalog/unitycatalog` @
  `7a3c269b52b9031f551ab54c382681e1cb5bba40`) and Apache Gravitino (`apache/gravitino` @
  `68038d33bd4bbf403a06c40ce828026074413379`).

I read every reference claim below at these commits. None of the four serves a change feed from the catalog. Lakekeeper
and Polaris push each change to sinks (NATS, Kafka, CloudWatch, a log, Polaris's own `events` table) and serve no read
of them. Gravitino hands its events to in-process listener plugins and forwards OpenLineage it was posted to an HTTP
sink. Unity Catalog has no change event at all; the nearest thing is its managed-Delta commit API, a per-table read of a
table's recent commits, which I use for the points where a pull door is the comparison. I record each as it is and do
not credit it with behaviour it lacks.

Abbreviations:

- `LK` = Lakekeeper `crates/lakekeeper/src`; `LKN` = `crates/lakekeeper-events-nats/src/lib.rs`; `LKK` =
  `crates/lakekeeper-events-kafka/src/lib.rs`.
- `PE` = Polaris `runtime/service/src/main/java/org/apache/polaris/service/events`; `PK` = Polaris
  `extensions/events/kafka/src/main/java/org/apache/polaris/extensions/events/kafka`.
- `UC` = Unity Catalog `server/src/main/java/io/unitycatalog/server`.
- `GL` = Gravitino `core/src/main/java/org/apache/gravitino/listener`; `GLin` = Gravitino
  `lineage/src/main/java/org/apache/gravitino/lineage`.
- `ce` = `services/catalog/src/catalog/api/v1/endpoints/commit_events.py`.
- `bus` = `packages/lakehouse/src/lakehouse/events/bus.py`.
- `cev` = `packages/lakehouse/src/lakehouse/events/cloud_events.py`.
- `cr` = `services/catalog/src/catalog/services/commit_reconcile.py`.
- `op` = `services/catalog/src/catalog/services/owed_publisher.py`.
- `doc` = `docs/COMMIT-EVENTS.md`.
- `design` = `docs/research/postgres-move/lh629-design.md`.

## 1. How a client follows changes

| | |
|---|---|
| **Lakekeeper** | The catalog pushes to sinks, and a client reads the sink. A commit calls `transaction_committed` (`LK/server/tables.rs:1519-1531`), whose CloudEvents publisher builds one event per changed table (it sends tabular changes only: tables, views and generic tables; namespace, warehouse, project, role and grant changes reach no broker) (`LK/service/events/publisher.rs:113-165`) and hands it to every configured backend: NATS (`LKN:79-85`), Kafka (`LKK:120-150`) or a log line (`LK/service/events/publisher.rs:97-110`, `:735-750`). No door of the catalog reads events back: `LK/api/management/v1/` names events only as the dispatch context of other doors. |
| **Polaris** | The catalog pushes to listeners. Each event goes on the local Vert.x bus (`PE/PolarisServiceBusEventDispatcher.java:43-47`) to the configured listeners (`PE/PolarisEventListeners.java:72-94`): Kafka (`PK/KafkaEventListener.java:82-109`), CloudWatch, OpenTelemetry, or its own `events` table (`PE/listeners/inmemory/InMemoryBufferEventListener.java:164-172`; `persistence/relational-jdbc/src/main/resources/postgres/schema.sql:123-135`). Nothing reads that table: every persistence implements `writeEvents` and none a read. The Iceberg REST spec Polaris serves has no events route (`spec/iceberg-rest-catalog-open-api.yaml`). |
| **Unity Catalog** | No change feed. The managed-Delta commit API answers a table's unbackfilled commits from a `start_version` (`UC/service/DeltaCommitsService.java:48-61`; `UC/persist/DeltaCommitRepository.java:332-378`): a pull per table, for a Delta client's commit coordination, not for following an estate. |
| **Gravitino** | In-process listener plugins (`GL/api/EventListenerPlugin.java:46-61`, `:111`, `:124`), called after each operation (`GL/TableEventDispatcher.java:182-205`; `GL/EventBus.java:154-161`). It ships two: the audit log writer (`core/src/main/java/org/apache/gravitino/audit/AuditLogManager.java:62-87`) and the lineage sink, which forwards OpenLineage events to an HTTP backend (`GLin/sink/LineageSinkEventListener.java:58-65`; `GLin/sink/LineageHttpSink.java:53-70`). No door reads events back (no `@Path` naming events or audit outside tests). |
| **rask** | A pull door on the catalog with a cursor: `GET /management/v1/commit-events?since&limit&table&namespace` (`ce:125-176`). It reads the commit topic's JetStream stream by sequence (`ce:236-264`; `bus:541-564`). The lakehouse's own consumers (maintenance's arrival lane, `services/maintenance/src/maintenance/services/queue_wire.py:34`) read the stream directly; a client reads only through the door. |

**Verdict: different on purpose.** ADR 0231 Decision 3 makes the feed a catalog door, and Decision 4 and ADR 0190 put
the lakehouse on the publishing side only: it holds no credential to a client's system, so it pushes to no sink a
client owns. Judging each event per table (point 5) needs the catalog in the read path, which a broker topic read
directly cannot give. Two references serve a history through the catalog, each per table: Unity Catalog's commit API, and Lakekeeper's task
log of background runs (`/management/v1/warehouse/{id}/task/list`, judged per table; read 2026-12-03 at `9d9b6778`).

## 2. The envelope and the body, and what identifies an event

| | |
|---|---|
| **Lakekeeper** | CloudEvents 1.0 (`LK/service/events/publisher.rs:664-697`). `id` is a fresh UUIDv7 per publish (`:145`), `source` is `uri:iceberg-catalog-service:<hostname>` (`:666`), `type` an operation name (`updateTable`, `createTable`, ...). Extensions carry `tabular-id`, `warehouse-id`, `name`, `namespace`, `prefix`, `num-events`, `sequence-number`, `trace-id` and `actor` (`:683-696`). `data` is the Iceberg request body (`:135`, `:237`; `LK/server/tables.rs:2523-2532`), or null for a drop or a register. |
| **Polaris** | Two shapes. The Kafka listener sends flat JSON (`event_type`, `event_id`, `timestamp`, table and namespace names, `realm_id`, `principal`, `request_id`; `PK/EventToJsonMapper.java:44-95`). A CloudEvents 1.0 mapper exists (`PE/CloudEventsEventJsonMapper.java:30-75`, `type` `org.apache.polaris.<event_type>`), but no main class uses it; only its test does. `event_id` is `UUID.randomUUID()` (`PE/PolarisEventMetadata.java:42-45`). |
| **Unity Catalog** | None as an event. A commit is a `DeltaCommitInfo` row identified by table and version (`UC/persist/DeltaCommitRepository.java:363-372`). |
| **Gravitino** | Java event objects to in-process plugins, not a wire format; an `AlterTableEvent` carries the changes and the table after them (`core/src/main/java/org/apache/gravitino/listener/api/event/AlterTableEvent.java:63-73`). The lineage sink forwards OpenLineage `RunEvent`s it was posted, as OpenLineage (`GLin/sink/LineageHttpSink.java:56`). |
| **rask** | CloudEvents 1.0 structured JSON whose `data` is the signed OpenLineage run or dataset event, unchanged (`cev:53-115`, `:124-144`). `id` is derived from the commit (the run identity and state, `cev:180-188`), so a door's publish and a reconciler's re-announcement of one commit carry one `id` (`doc:321-323`). `type` is `rask.lineage.run.<state>.v1` or `rask.lineage.dataset.v1` (`cev:191-194`), `subject` is `table:<uuid>` for one written table (`cev:197-204`), and the trace context rides as CloudEvents' tracing extension (`cev:75-80`). A row adds the stream's `seq` (`ce:161`; `doc:80-83`). |

**Verdict: different on purpose.** The envelope is the same standard Lakekeeper uses. The body differs on purpose:
ADR 0231 keeps lineage in the catalog's own events because "Lance engines have none", and ADR 0156 carries the run on
the commit. The identity differs on purpose too: both references mint a random id per publish, which identifies a copy;
rask derives it from the commit so the stream's duplicate window and a follower can identify the event across copies
(`cev:1-7`).

## 3. Delivery from the change to the follower, and what repairs a lost event

| | |
|---|---|
| **Lakekeeper** | At most once. The event is queued on a bounded channel (`LK/serve.rs:257`, capacity 1,000) with a 50 ms send timeout (`LK/service/events/publisher.rs:577`, `:591-614`); a full channel loses it with a warning. A sink failure is a warning (`:706-722`; `LK/service/events/dispatch.rs:67-80`). NATS is a core publish, not a JetStream one, so the server does not acknowledge it (`LKN:80-84`). Nothing repairs a lost event. |
| **Polaris** | At most once. The Vert.x bus is local (`PE/PolarisServiceBusEventDispatcher.java:43-47`); a full listener backlog rejects the task (`PE/PolarisEventListeners.java:183-189`), and a scheduling or delivery error is logged (`:133-140`, `:156-163`). The Kafka listener logs a failed send (`PK/KafkaEventListener.java:92-108`). The table listener retries a flush five times, then logs it (`PE/listeners/inmemory/InMemoryBufferEventListener.java:164-177`). Nothing repairs a lost event. |
| **Unity Catalog** | Not applicable: the commit API reads the commit rows themselves (`UC/persist/DeltaCommitRepository.java:346-376`). |
| **Gravitino** | At most once. An async listener's queue (`GL/EventListenerConfig.java:36-42`, capacity 3,000) drops an event when full (`GL/AsyncQueueListener.java:205-219`). The HTTP lineage sink logs a failed emit (`GLin/sink/LineageHttpSink.java:56-70`). |
| **rask** | At least once. Each commit's announcement is a row the catalog owes the bus, written signed right after the Lance commit, published by the door, and sent by the relay when the bus did not take it (`op:1-11`; `doc:305-313`). A crash between the commit and the row is repaired by the reconciler, which now judges a version announced by its `rask.provenance` row (`cr:13-21`). A commit published with no row is announced again (`doc:328-329`), so the stream may hold it twice under one `id` (`doc:51-52`). |

**Verdict: different on purpose, and stronger than every reference.** ADR 0230 §7 makes every event a row owed, and
LH-497 makes the commit itself the outbox. A commit's put-if-absent is the object store's, so no row can share its
transaction (ADR 0230 §3); the reconciler is what closes that window, and it now needs no Lance table and no lineage
service (ADR 0231 Decision 5).

## 4. Ordering, the cursor, replay, and retention past the cursor

| | |
|---|---|
| **Lakekeeper** | The broker's. Kafka records are keyed by `tabular-id` (`LKK:121-131`), so one table's events keep their order in one partition. NATS is a core subject with no stored order (`LKN:80-84`). Each event carries `sequence-number` and `num-events` within one transaction (`LK/service/events/publisher.rs:141-159`). The follower stores a broker offset; replay and an expired offset are the consumer's configuration, not the catalog's. |
| **Polaris** | The broker's. Kafka records are keyed by the random event id (`PK/KafkaEventListener.java:84-85`), so one table's events spread over partitions with no order between them. |
| **Unity Catalog** | Per table, by version. The caller sends `start_version` and optional `end_version` (`UC/persist/DeltaCommitRepository.java:336-344`), and is told `latest_table_version` (`:371-372`). Commits below the retained window are not served (`:166-176`), and the answer does not say they were dropped. |
| **Gravitino** | None. In-process delivery, no cursor. |
| **rask** | The stream's sequence. The cursor is the sequence of the last message the page read, served or not (`ce:250-263`), the same on every replica (ADR 0216). No `since` is the newest `limit`; `since=0` reads from the oldest the stream holds (`ce:244`; `bus:187-196`). `reset` is the stream's gap: retention removed what followed the cursor, or the stream was made again (`bus:198-203`; `doc:39-44`). The follower is told to order one table's writes by `rask_lance.version`, never by `seq` (`doc:45-46`, `:364-369`). |

**Verdict: different on purpose.** ADR 0216 and ADR 0231 Decision 3 make the stream's sequence the cursor so any
replica answers any cursor. The explicit `reset` goes further than every reference: a Kafka consumer's lost offset is
its client's setting, and Unity Catalog's commit API does not say what it no longer holds.

## 5. Authorization of what a follower sees

| | |
|---|---|
| **Lakekeeper** | None in the catalog. Whoever reads the topic reads every event of every warehouse; access is the broker's credential (`LKN:34-62`) and the broker's ACLs. |
| **Polaris** | None in the catalog. Every listener receives every event of its types (`PE/PolarisEventListeners.java:72-94`); a Kafka reader reads the topic whole. |
| **Unity Catalog** | Per table on the commit API: `USE_CATALOG`, `USE_SCHEMA`, and `OWNER` or `SELECT` on the table (`UC/service/DeltaCommitsService.java:48-57`). |
| **Gravitino** | None. Listeners are server plugins; the lineage intake asks `CAN_ACCESS_METADATA` of the poster (`GLin/source/rest/LineageOperations.java:55-64`), not of a reader. |
| **rask** | Per event at the read. Any signed-in caller may ask (`ce:22-26`). An event is served when the caller holds `can_get_metadata` on every table it names (outputs, inputs, `dataset`), asked in one batch a page (`ce:299-311`). An event naming no table, or a dataset with no table uuid, is served only to the event-feed account (`ce:16-19`, `:283-284`). That account (`can_read_event_feed` on the estate root, the owner or an `event_reader`) reads every event, asked once a request (`ce:179-190`). A revoked grant takes effect at the next read (`doc:60`). A hidden event moves the cursor (`doc:61`). |

**Verdict: different on purpose, and the same as Unity Catalog's per-table read.** ADR 0231 Decision 3 ("judges each
event per table at the read") and zero trust: a broker topic read whole, as both Iceberg references leave it, gives one
account every tenant's changes. See Notes for what a hidden event still discloses.

## 6. Verification

| | |
|---|---|
| **Lakekeeper** | None. No signature is made or checked (`LK/service/events/publisher.rs`, `LKN`, `LKK`, whole files). |
| **Polaris** | None (no signing in `PE` or `PK`). |
| **Unity Catalog** | Not applicable. |
| **Gravitino** | None (no signing in `GL` or `GLin`). |
| **rask** | Every message is verified before it is served, against the published keys of the signers the estate lists, under the signature doors' rule (`ce:287-296`). A refused event is passed over and counted; one whose signers' keys cannot be read yet ends the page before it (`ce:256-262`), so it is served once they can be. The event-feed account and a caller with authorization off are verified too (`ce:153-160`). |

**Verdict: different on purpose.** ADR 0216 §2 and the zero-trust fact: an event on the bus is trusted for what its
signature proves, not for where it was read. No reference signs its events.

## 7. Filters and paging bounds

| | |
|---|---|
| **Lakekeeper** | None in the catalog. A Kafka consumer can read one table's partition by key (`LKK:121-131`). |
| **Polaris** | Per listener, by event type or category, in server configuration (`PE/PolarisEventListeners.java:96-116`). Not per follower. |
| **Unity Catalog** | One table per call, at most 10 commits a page (`UC/persist/DeltaCommitRepository.java:147`, `:358-361`). |
| **Gravitino** | None. |
| **rask** | `table` and `namespace`, each resolved once to a uuid as the caller's token sees it; an id the caller may not see is refused as absent (`ce:193-215`). A page reads 1 to 500 messages, default 100 (`ce:63-65`, `:139`). No filter by event type. |

**Verdict: the same as Unity Catalog's per-table read, with a bounded page.** rask's namespace filter has no reference
counterpart. Polaris's type filter configures what a sink receives, not what a follower asks; see Notes.

## 8. Scaling of the read path

| | |
|---|---|
| **Lakekeeper** | The catalog is not in the read path. It publishes and forgets; readers load the broker. |
| **Polaris** | The same: it publishes; readers load Kafka or CloudWatch. |
| **Unity Catalog** | In the catalog, and cheap: one repeatable-read transaction over one table's few commit rows (`UC/persist/DeltaCommitRepository.java:346-376`), at most 10 returned. |
| **Gravitino** | No read path. |
| **rask** | In the catalog, stateless across replicas (ADR 0216 Decision 4). A page costs one read of the subject's last message and then one `$JS.API.STREAM.MSG.GET` per message, sequentially (`bus:550-561`, `:914-926`): up to 501 round trips at `limit=500`. Each message is then verified (`ce:256`, one Ed25519 check in the thread pool), the page's tables are asked in one batch, and the event-feed relation once (`ce:153`, `:306`). The filter is applied last (`ce:161`), so a follower of a quiet table pays the full page. Nothing bounds concurrent feed pages: the catalog's load shed seats only bulk table writes (`services/catalog/src/catalog/api/load_shed.py:1-11`, `:46-48`). The feed runs on the replicas that serve the write path. |

**Verdict: gap.** ADR 0231's Consequences say "The catalog serves the feed and the lineage reads as well as the write
path, so those reads must scale apart from it". The build scales the feed with catalog replicas and nothing else
(`design` § The four facts), with no bound between feed polls and writes. Both Iceberg references keep the read off
the catalog entirely, and Unity Catalog's in-catalog read is bounded to ten rows of one table. The cost figures above
are read from the code, not measured.

## 9. Retention

| | |
|---|---|
| **Lakekeeper** | The broker's. The catalog configures none. |
| **Polaris** | The broker's for Kafka. Its `events` table has no deletion in any persistence (`writeEvents` only). |
| **Unity Catalog** | Fixed constants: up to 10 unbackfilled commits and 100 backfilled below them per table, not configurable (`UC/persist/DeltaCommitRepository.java:140-147`, `:168-176`). |
| **Gravitino** | None for events. |
| **rask** | The stream's: `max_age` from `nats.streamMaxAgeSeconds` (`chart/templates/nats-stream-job.yaml:124`; `chart/values.yaml:1261-1262`, seven days), `discard: old`. The render refuses a reconcile horizon at or past it (`chart/values.yaml:690-693`), so the reconciler never announces what a follower could no longer read. |

**Verdict: the same.** ADR 0231 Decision 3: "The stream's retention is the feed's". As with Lakekeeper and Polaris,
retention is the stream's, set here from git.

## 10. What an event discloses, and to whom

| | |
|---|---|
| **Lakekeeper** | The whole request: an `updateTable` carries the Iceberg commit's requirements and updates (schemas, a location change, properties), a `createTable` the create request (`LK/service/events/publisher.rs:135`, `:237`), and the actor as principal or principal and role (`:30-57`). To whoever reads the topic. |
| **Polaris** | A denylist strips attributes carrying credentials before any listener without raw access sees the event: the principal, a principal update, the catalog (its storage credentials) and a notification request (`PE/DefaultEventSanitizer.java:47-57`, `:83-95`). The Kafka body names tables, the principal and its activated roles (`PK/EventToJsonMapper.java:44-95`). The table listener stores each table's location and schema (`PE/listeners/PolarisPersistenceEventListener.java:292-308`). |
| **Unity Catalog** | A commit's file and version facts, to a reader with `SELECT` on the table (`UC/service/DeltaCommitsService.java:48-57`). |
| **Gravitino** | The table after a change, to in-process plugins (`core/src/main/java/org/apache/gravitino/listener/api/event/AlterTableEvent.java:63-73`). |
| **rask** | The whole event: each output's schema facet and storage location (the `symlinks` facet, `doc:105-107`), the author's subject (`doc:86`), the run, job and inputs. To a reader of every table it names, who can describe those tables anyway (`ce:299-311`). To the event-feed account, every table's in every warehouse (`doc:63-68`). |

**Verdict: different on purpose.** ADR 0231's Consequences record that granting `event_reader` discloses every table's
schema and location, since a client's lineage tool needs the event whole. A per-table reader sees no more than its
describe shows. rask's events carry no credential, so Polaris's denylist has nothing to strip here.

## 11. Signals when events cannot be delivered or read

| | |
|---|---|
| **Lakekeeper** | A histogram of listener duration (`LK/service/events/dispatch.rs:14-27`) and warning logs on a failed publish (`LK/service/events/publisher.rs:609-612`, `:709-715`). No count of lost events. |
| **Polaris** | Logs only (`PE/PolarisEventListeners.java:133-140`, `:156-163`; `PK/KafkaEventListener.java:94`, `:107`). |
| **Unity Catalog** | Not applicable. |
| **Gravitino** | A count of dropped events, logged at most once a minute (`GL/AsyncQueueListener.java:180-202`). Not a metric. |
| **rask** | `catalog.commit_feed.unreadable` and its alert `CatalogCommitFeedUnreadable` (`ce:83-88`; `deploy/alerting/rules.yml:432-445`). `catalog.commit_feed.events` by outcome: served, unparseable, refused, hidden, unidentified (`ce:75-82`, `:162-165`). Upstream of the feed: `CatalogEventsOwedAging`, `CatalogEventsRefused`, `CatalogEventsSentWithoutRow`, `CatalogCommitsReannounced` (`rules.yml:179`, `:195`, `:287`, `:378`), the new `catalog.provenance.unrecorded` (`op:56-67`), and `MaintenanceArrivalRefusingEvents` for a forged event on the commit topic (`rules.yml:717`). |

**Verdict: the same.** No reference counts lost or unreadable events as a metric, and rask counts and pages on more than
any of them. Two uncounted cases are in Notes.

## 12. Dependence on an external broker

| | |
|---|---|
| **Lakekeeper** | Optional. Without NATS or Kafka configured no event leaves (`LKN:21-32`). With the broker down the publish fails, is logged, and the event is lost; the request is unaffected (point 3). |
| **Polaris** | Optional, the same way: a listener's failure is logged. |
| **Unity Catalog** | None. |
| **Gravitino** | None for events; the HTTP lineage backend is optional. |
| **rask** | Required: the feed is the stream (ADR 0231 Decision 3). With the bus down a page is 503 code 17 with `Retry-After` and is counted (`ce:243-248`; `doc:75-76`), and a follower loses nothing the stream keeps. Writes still commit; their events stay owed in Postgres for the relay (`doc:305-313`). |

**Verdict: different on purpose.** ADR 0231 Decision 3 and ADR 0216 make the stream the record; the outbox (ADR 0230
§7) is what keeps a broker outage from losing an event, where every reference loses it.

## Count

- The same: 3 (points 7, 9, 11).
- Different on purpose: 8 (points 1, 2, 3, 4, 5, 6, 10, 12).
- Gaps: 1 (point 8).

**Total: 12 points: 3 the same, 8 different on purpose, 1 gap.**

## Gaps

- **The feed's read path does not scale apart from the write path** (point 8). ADR 0231's Consequences require it;
  the build runs every feed page on the catalog replicas that serve writes, with no bound on concurrent pages, and a
  page can cost up to 501 sequential stream reads and 500 signature checks. Lakekeeper and Polaris keep reads off the
  catalog (`LKN:79-85`; `PK/KafkaEventListener.java:82-109`), and Unity Catalog bounds its in-catalog read to ten rows
  of one table (`UC/persist/DeltaCommitRepository.java:147`, `:358-361`). **Smallest change:** give the commit feed a
  seat count of its own in the catalog's load shed (`load_shed.py`), refusing a page past it with 429 and
  `Retry-After` as bulk writes are, from a chart value. That bounds the feed's share of a replica, which is the
  property ADR 0231 asks for. Separating it fully (the same image as a read-only Deployment behind its own HTTPRoute
  rule for `/api/catalog/management/v1/commit-events`) is the larger option and a decision for the owner.

## Notes (no gap)

- **A page reads one message per request.** `design` says a page is "one read of the stream", and ADR 0216 says "one
  read per message after the caller's cursor"; the code does the second (`bus:914-926`). The stream is declared
  `allow_direct: true` (`chart/templates/nats-stream-job.yaml:124`). A batched direct get would make a page one or a few
  requests; it needs `$JS.API.DIRECT.GET.LINEAGE` on the catalog's bus user, which `design` says holds only
  `MSG.GET`. Not measured. It would shrink the gap above without closing it.
- **The filter runs last.** A message is verified and its tables asked of OpenFGA before the `table` and `namespace`
  filters drop it (`ce:256`, `:160-161`). Matching the filter first, on the uuids `_announcement` already parsed
  (`ce:278-284`), would spare a quiet-table follower nearly every check, at no change to what it is served.
- **One hidden input hides the whole event.** A reader of a table who may not see one of its inputs is not served that
  table's commit at all (`ce:308-311`), where the lineage doors drop the hidden table and say `complete: false` (ADR
  0231 Decision 2). A grant revoked on an input after the write hides the output's own history from its readers. The
  rule is stated (`doc:56-61`); whether the feed should serve the event with the hidden input cut out is a decision.
- **The cursor discloses the estate's commit volume.** Every signed-in caller may poll (`ce:22-24`), and the cursor
  moves past hidden events (`doc:61`), so a caller holding nothing learns how many announcements every tenant made, and
  when. `doc:61` says a seq number discloses nothing about a table, which holds per table but not in aggregate.
  Lakekeeper and Polaris have no such door; Unity Catalog's commit API answers one table the caller may read.
- **No filter by event type.** A follower that wants only writes reads every dataset change too. Polaris lets a sink
  choose event types (`PE/PolarisEventListeners.java:96-116`). Nothing in ADR 0231 or `design` asks for it.
- **A catalog the chart names no bus answers cursor 0 with `reset: false`** (`ce:155-157`), which reads, by the cursor
  rule (`doc:37-44`), as a cursor lower than `since` with no reset. The catalog then serves no feed at all; a 503 or a
  stated `reset` would keep the rule.
- **`reset` is audited, not counted** (`ce:166-175`). No series shows followers falling behind retention, which is the
  one way a follower loses events. A `reset` outcome on `catalog.commit_feed.events` would.
- **`refused` and `unparseable` are counted on every follower's read** (`ce:254`, `:262`), so the counter scales with
  the number of followers. The paging signal for a forged event on the commit topic is maintenance's
  (`MaintenanceArrivalRefusingEvents`, `rules.yml:717`), which counts once, and lineage's alert goes with #881.

## Not confirmed, and where I looked

- **Polaris's CloudEvents mapper is unused.** `grep -rn CloudEventsEventJsonMapper` over the tree finds only its own
  file and its test. A listener might reach it by reflection or configuration I did not read; I read `PK` and
  `AwsCloudWatchEventListener.java` around its serialisation (`:160-190`), which uses its own `ObjectMapper`.
- **That Polaris never reads its `events` table.** Every persistence implements `writeEvents`; I found no `SELECT` on
  `events` in `persistence/relational-jdbc` and no read method on `PolarisEventManager`. I did not read the NoSQL
  persistence past `writeEvents`.
- **Lakekeeper's Kafka producer guarantees.** `acks` and idempotence are whatever the operator's `conf` map sets
  (`LKK:41-53`); I did not read librdkafka's defaults. The 1 s send timeout and the warning on failure hold either way.
- **Gravitino's Iceberg REST server.** I read `GL`, `GLin` and the audit manager; I did not read
  `iceberg/iceberg-rest-server` for an events route of its own. No `@Path` naming events exists outside tests in the
  whole tree.
- **Unity Catalog's other changes.** Its audit sink records only credential issues, grants and cleanups
  (`UC/audit/AuditRecord.java:18-25`), not table changes. I did not search the Iceberg REST service it serves for an
  events route beyond `UC/service/IcebergRestCatalogService.java`'s name.
- **The cost of a feed page in rask.** Inferred from the code (`bus:914-926`, `ce:243-311`). Not measured.
- **rask's live behaviour.** I ran nothing. Every rask claim is from the code at `6e881b0e7`, `design` and `doc`.

## Measured after the note (2026-12-01, helm revision 174)

The gap of point 8 was read from the code. Measured on the dev estate afterwards, reads only, one catalog pod with a
limit of one CPU and 1,001 messages on the stream: a feed page with nothing new, 8 ms; a page of 100 from the oldest
message, 113 ms; a page of 500, 437 ms for the event-feed account and 906 ms for a reader judged per table (19 of the
500 served); a namespace listing alone, 37 ms, and the same listing while 8 followers each paged 500 events in a loop,
2,226 ms (worst 3,178 ms). The owner chose a seat limit on the feed, built in #881, with the five smaller observations.
