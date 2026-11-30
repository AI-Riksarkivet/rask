# LH-624 as built, against Lakekeeper and Polaris

On 2026-11-30 I compared what #873 (LH-624) built, `rask.events_owed` and everything that writes, sends, judges, lists
and prunes its rows (rask `main` at `fb30fe892`, the row's code in `9015e137e`, `3d3792aad` and `e2e5813ff`), with how
Lakekeeper (`lakekeeper/lakekeeper` main @ `0b7ab28489e50197d696b23c957db45a12997abe`) and Apache Polaris
(`apache/polaris` main @ `e71bde14ea66a01e73469959d10bdea27924da97`) handle the same thing in their source. I read
every reference claim below at these commits. I used rask's older studies (`lakekeeper.md`, `polaris-gravitino-unity.md`)
and the issue's "Reference answers" (read at Lakekeeper `2ee5516c`) only to find where to look. Where the source has
moved since then, the point says so.

Abbreviations: `LK` = `crates/lakekeeper/src`, `LK-pg` = `crates/lakekeeper-storage-postgres`, `PS` =
`runtime/service/src/main/java/org/apache/polaris/service`, `PD` = `site/content/in-dev/unreleased`, `eo` =
`services/catalog/src/catalog/services/events_owed.py`, `op` = `services/catalog/src/catalog/services/owed_publisher.py`,
`relay` = `services/catalog/src/catalog/api/events_relay.py`, `design` = `docs/research/postgres-move/lh624-design.md`.

## 1. Where an event is recorded, relative to the change it announces

| | |
|---|---|
| **Lakekeeper** | Not recorded anywhere. Listeners run after the commit: `dispatch_event!` (`LK/service/events/dispatch.rs:56-89`) is called after `t.commit()`, e.g. drop table commits at `LK/server/tables.rs:981` and emits at `:994` (`emit_table_dropped_async`). User events are `tokio::spawn`ed after commit (`dispatch.rs:364-401`). The cloud-events listener puts each event on an in-memory `mpsc` channel of 1000 (`LK/serve.rs:257`) with a 50 ms `send_timeout` (`LK/service/events/publisher.rs:574-616`). |
| **Polaris** | Not recorded in the change's transaction. `PD/events.md:121-123`: "They are not written in the same transaction as the operation they describe". Dispatch publishes to the in-process Vert.x bus (`PS/events/PolarisServiceBusEventDispatcher.java`, `dispatch`). The optional persistence listener writes an `events` table (`persistence/relational-jdbc/src/main/resources/postgres/schema.sql:123-135`) from an in-memory buffer flushed every 5 s or 5 events (`PS/events/listeners/inmemory/InMemoryBufferEventListener.java`, `flush`). |
| **rask** | Three kinds (`design` § Three kinds; ADR 0230 §7 amended 2026-11-30). (1) A change that is a row writes its event `owed` in the same transaction (`eo:141-157`, `owe`). (2) A change in OpenFGA or the object store by a door that can be judged writes its events `intended`, with evidence, in a transaction that commits before the change (`eo:272-304`, `intend`), and marks them owed after (`eo:312-323`). (3) Any other change, a data commit among them, writes its row in a transaction of its own right after the change (`op:178-205`, `OwedPublisher.owe`). |

**Verdict: on purpose.** ADR 0230 §7 and its "Not chosen" entry: "Events are not sent best effort after the commit:
provenance is built from them, maintenance is driven by them." Kind 3 still loses an event to a death between the change
and the row. `design` says so, and says each such door joins kind 1 when its record becomes a row (#867 to #872), with a
data commit kept by the commit reconcile.

## 2. Delivery guarantee

| | |
|---|---|
| **Lakekeeper** | At most once. A full channel or a timeout drops the event with `warn!` (`publisher.rs:607-613`). A sink error is `warn!` and the event is gone (`publisher.rs:707-718`). The NATS sink is a core `client.publish` with no acknowledgement (`crates/lakekeeper-events-nats/src/lib.rs:76-85`). A process death loses the channel's contents. |
| **Polaris** | Best effort, stated in `PD/events.md:117-136`. A failing listener loses the event, a bounded backlog drops events, and Kafka/CloudWatch send failures are not retried. A failed persistence flush is retried 5 times (`@Retry(maxRetries = 5)`, `InMemoryBufferEventListener.flush`) and then discarded (`onFlushError`). "Buffered events are lost if the process terminates abruptly" (`:135-136`). |
| **rask** | At least once for kinds 1 and 2, and for kind 3 once its row is written. The door publishes after its transaction commits and marks the row `sent` (`op:153-162`, `:202-205`). A publish the bus did not take leaves the row owed for the relay. A death after the commit leaves the row, and the relay sends it (`relay:1-34`). Change 1's live drill (issue comment, helm rev 163) killed the pod with two rows owed, and the relay sent both. With the database away after a kind 3 change, the event is published once with no row (`op:186-199`, `direct`). That is counted `no_row` and warned by `CatalogEventsSentWithoutRow` (`deploy/alerting/rules.yml:287-292`). |

**Verdict: on purpose.** Same reason as point 1. The `no_row` path is a stated property (`design` § Change 3 as built,
"Never fails the door", property (b)).

## 3. The relay or dispatcher: how rows are picked

| | |
|---|---|
| **Lakekeeper** | There is no event relay. Its task queue claims one due task per queue name with `FOR UPDATE OF t SKIP LOCKED LIMIT 1` and sets `status='running'`, `attempt = attempt + 1` in the same statement, fenced by `WHERE task.attempt = p.attempt` (`LK-pg/src/tasks.rs:639-700`). Many workers can pick concurrently, and the row lock lasts only for the picking statement. |
| **Polaris** | There is no event relay. Its task queue (`loadTasks`, `polaris-core/.../AtomicOperationMetaStoreManager.java:1504-1565`) leases tasks by writing `LAST_ATTEMPT_EXECUTOR_ID`, `LAST_ATTEMPT_START_TIME` and `ATTEMPT_COUNT` into the task entity, with a timeout `POLARIS_TASK_TIMEOUT_MILLIS`. |
| **rask** | One timer, `catalog-events-relay` (`services/catalog/src/catalog/api/timers.py:27,49`), every 10 s (`core/config.py:296`). Each window is claimed by one conditional write on the store (`packages/lakehouse/src/lakehouse/timers.py:1-17`, `turn` `:193-220`). The tick reads up to 500 rows `WHERE state='owed' AND owed_at <= now() - 5 s ORDER BY seq` (`eo:213-224`, `relay:95`, `:340-352`). It verifies, publishes and marks each in turn, with no transaction held across the bus call (`relay:309-337`). There is no `FOR UPDATE SKIP LOCKED` and no claimed state. |

**Verdict: different, and equal on correctness.** rask runs one relay, not many workers, and leans on the message id
(point 5) to make a second send harmless. `design` § Sending states the reasons: "one replica a window", "It holds no
transaction across a bus call", "Twice is harmless". A tick that outlasts its 10 s window can overlap the next
replica's tick. That is inferred from `timers.py`, which claims windows and not leases. Two relays would then publish
the same rows, and the stream's 120 s duplicate window stores each once (`chart/templates/nats-stream-job.yaml:124`).
The marks are state-predicated (`eo:191-210`), so nothing is lost. Throughput is one relay's (at most 500 rows a
tick). Doors send their own rows at once, so the relay carries only the backlog. Note: the issue's "Takes" line named
Lakekeeper's `SKIP LOCKED` claim. No rask document records that it was not taken, or why. See Notes.

## 4. Reading committed rows without skipping late commits

| | |
|---|---|
| **Lakekeeper** | `cache_change_log` rows carry `xid xid8 default pg_current_xact_id()` with primary key `(xid, id)` (`LK-pg/migrations/20261021120000_cache_change_log.sql:3-14`). The reader keeps the previous `pg_snapshot` and returns rows visible now that were not visible then (`LK-pg/src/cache_change_log/reader.rs:87-105`). Its test claims "Every committed row is returned exactly once, and no row that was rolled back" (`:480-481`). This is cache invalidation, not events. |
| **Polaris** | Nothing comparable found. The persistence listener only writes, and there is no reader of the `events` table (`PD/events.md:110-113`: "no retention, purge, or query API"). |
| **rask** | No cursor. The relay chooses rows by `state = 'owed'`, so a row that commits after a later `seq` is read on the next tick (`eo:213-224` docstring). Two readers do keep cursors, and neither loses a row. The refused-events door pages by `seq > after` (`eo:237-245`), so a row refused after a reader paged past its `seq` shows on the next listing from the start. The filings pass resumes past `(owed_at, filing)` (`eo:370-389`, `relay:130-134`), so a filing whose transaction commits late with an earlier `now()` is deferred until the pass returns to the oldest, not lost (inferred from `FilingsResume`: "None starts again from the oldest"). |

**Verdict: same outcome, by a simpler means.** Reading by state answers "what is still owed" without a snapshot diff,
because rask's question is what is unsent, not what changed since the last read. The design says so ("A row is never
chosen by a cursor, so a row that commits late is not skipped").

## 5. Idempotency and duplicates

| | |
|---|---|
| **Lakekeeper** | Each event gets a fresh `Uuid::now_v7()` when it is published (`publisher.rs:143-145`), so a re-emit would carry a new id. The NATS publish sets no `Nats-Msg-Id` (`events-nats/src/lib.rs:79-83`). Kafka keys by `tabular-id`, not by event (`crates/lakekeeper-events-kafka/src/lib.rs:120-131`). At most once, so no dedup is needed. Tasks deduplicate on enqueue with `ON CONFLICT (project_id, warehouse_id, entity_type, entity_id, queue_name) DO NOTHING` (`LK-pg/src/tasks.rs:519`). |
| **Polaris** | `events.event_id` is the primary key (`schema.sql:126,134`). The Kafka listener keys records by event id (`PD/events.md:141-143`). Neither has a broker-side dedup. |
| **rask** | The row's `event_id` is the envelope id and the JetStream `Nats-Msg-Id` (`op:73-86`; `packages/lakehouse/src/lakehouse/events/bus.py:510-538`), deduplicated inside 120 s. On a duplicate acknowledgement the bus reads the stored message back and tells "same event" from `MessageIdTakenError` (`bus.py:527-532`). One id is one row (`eo:141-157`, `ON CONFLICT … RETURNING` the standing row). A versioned announcement's run id is derived from its commit, so the reconcile's event and the door's share an id (`commit_reconcile.py:1-20`). Beyond the window, consumers key on `event_id` (`docs/COMMIT-EVENTS.md:155-161`, `:198-205`). |

**Verdict: on purpose, and stricter than both.** At-least-once delivery requires a stable id. Neither reference
delivers more than once, so neither needs one.

## 6. Ordering given to consumers

| | |
|---|---|
| **Lakekeeper** | Within one commit request, the events carry `num-events` and `sequence-number` extensions (`publisher.rs:150-152`, `:687-692`). Kafka keys by tabular id, so one table's events share a partition. There is no stated order across requests. Requests dispatch inline or spawn (`dispatch.rs:101-108`), which is inferred to give no cross-request order. |
| **Polaris** | "There is no ordering guarantee across listeners". Kafka is keyed by event id, and a single-partition topic is recommended for FIFO (`PD/events.md:141-143`). |
| **rask** | No order is guaranteed. Relayed and reconciled events arrive after later ones, and readers order a table's writes by `rask_lance.version`, never by arrival (`docs/COMMIT-EVENTS.md` § Delivery, "Order"). The relay sends in `seq` order and stops at the first bus failure (`relay:331-334`), so relayed rows keep write order among themselves. |

**Verdict: same.** None of the three orders across requests. rask states the rule readers must follow.

## 7. A change whose outcome must be judged after a crash

| | |
|---|---|
| **Lakekeeper** | A drop and its expiration or purge task are inserted in one transaction (`LK/server/tables.rs:903-981`). The authorizer cleanup after commit is "best-effort" (`:983-992`, error logged and dropped). A crash after the commit leaves the task to run, and the authorizer tuples orphaned. Tasks carry a heartbeat lease, and a timed-out attempt is failed and retried (`LK-pg/src/tasks.rs:609-633`, `:909-969`). Nothing judges whether an outside change landed. |
| **Polaris** | The drop and its cleanup task are not atomic. The source says so: "TODO: Add a way to create the task entities atomically with dropping the entity; … it's possible that the entity is dropped but we don't have any persisted task records that will carry out the cleanup" (`polaris-core/.../AtomicOperationMetaStoreManager.java:1259-1262`). A task's lease is its executor id and start time (`:1536-1543`). |
| **rask** | `intended` rows carry a `filing`, `evidence` and a lease (`announcement_intents.LEASE`, 15 min). Past it, the relay judges each filing by its evidence against the store and OpenFGA, then marks its events owed or deletes them (`relay:362-383`; `services/catalog/src/catalog/api/announcing.py:1-12`, `settle_left`). It resumes past the filings it left (`eo:370-389`). A takeover rule makes one change one event across requests (`eo:272-304`; `design` § Change 2 as built). |

**Verdict: on purpose, and stricter than both.** ADR 0205 (amended 2026-11-30) covers changes outside the database that
cannot share its transaction. Neither reference announces such a change. Lakekeeper's task queue is a transactional
outbox only for work inside its own database.

## 8. Poison or undeliverable events

| | |
|---|---|
| **Lakekeeper** | Events are dropped on any failure (point 2). Tasks follow `RetryPolicy`: `max_retries`, a per-queue `retry_decision`, jittered backoff, then the task fails (`LK/service/tasks/mod.rs:89-175`, `:226-238`). |
| **Polaris** | Events are dropped after the flush retries. Tasks: three in-process attempts with a growing delay, and a terminal error is not retried in-process (`PS/task/TaskExecutorImpl.java:180-214`). |
| **rask** | A row that is invalid, unsigned by this catalog, under another id, oversize, or whose id the stream holds for another event is marked `refused` with a reason (`relay:309-330`, `eo:202-210`, kept to 500 chars). It is kept, counted, and listed at `GET /management/v1/events-owed/refused`, then retried or ended at `POST …/{id}/retry` and `DELETE …/{id}`, which are gated and audited (`services/catalog/src/catalog/api/v1/endpoints/events_owed.py:62-107`). Any `TimeoutError` or `BusUnavailableError` stops the whole pass, and every row stays owed (`relay:331-334`). Every `NatsError` maps to `BusUnavailableError` (`bus.py:535-536`). |

**Verdict: on purpose for permanent refusals, gap for a failure local to one lane.** Keeping and listing refused rows is
the issue's own line ("kept, with a reason, for the dead-letter doors"). But the pass stops on any bus error of one
row, whichever topic. If one lane's stream refuses publishes while the other's accepts (the lineage stream absent or
denied), every owed control row behind the first lineage row waits too, with no refusal and no per-row give-up. This is
inferred from the code and not measured. Lakekeeper's per-task retry limit has no counterpart.

## 9. Signing or authenticating events to consumers

| | |
|---|---|
| **Lakekeeper** | None. The events carry an `actor` extension (`publisher.rs:63-70`), and `publisher.rs` has no signature. |
| **Polaris** | None. "Retention, access control, tamper evidence, and querying of records are properties of the system that receives the events" (`PD/events.md:35-36`). |
| **rask** | Each row's body is the envelope signed when the row is written (Ed25519, `services/catalog/src/catalog/services/owed_control.py:10-14`). The relay verifies each row against this catalog's published keys before it publishes (`relay:156-178`, `:279-298`), and refuses one that fails. A marker the catalog sends unsigned by design is never written as a row (`design` § Change 2 and 3 as built). |

**Verdict: on purpose (zero trust; XC-078).** The relay is also the check that a row someone inserted cannot become a
signed event.

## 10. Retention and pruning of sent events

| | |
|---|---|
| **Lakekeeper** | No event store. `cache_change_log` is pruned by age in batches of 10,000 under an advisory lock (`LK-pg/src/cache_change_log/retention.rs:7-30`). `task_log` has a cleanup queue (`LK-pg/src/tasks/cleanup_task_logs_older_than.rs`). |
| **Polaris** | "Polaris provides no retention, purge, or query API" for `events` (`PD/events.md:110-113`). |
| **rask** | Each relay tick deletes `sent` rows older than `events_sent_retention_days` (7, `core/config.py:301`; chart `catalog.eventsRelay.sentRetentionDays`) through the partial index on `settled_at` (`eo:227-234`; migration `r0007_events_owed.py:52-53`). Refused rows stay until an operator ends them, and `intended` rows are judged. |

**Verdict: same intent as Lakekeeper's log pruning.** rask runs one unbatched delete per tick. At a 10 s period, each
delete removes about 10 s worth of rows (inferred), so batching is not needed at today's rates.

## 11. Observability

| | |
|---|---|
| **Lakekeeper** | A listener-duration histogram (`dispatch.rs:19-40`), and a counter of task attempts failed by heartbeat timeout (`LK/service/tasks/queue_metrics.rs`). Dropped events are only `warn!`. I found no counter of them in `publisher.rs` or `dispatch.rs`. |
| **Polaris** | Errors are logged (`PD/events.md:124-129`). I found no event metric in the listener files read. |
| **rask** | Gauges `catalog.events_owed.owed`, `.oldest_age`, `.refused` and `.oldest_intended_age`, and the counter `.refusals` by reason (`relay:203-236`). Also counters for filings left or unreadable, and `lineage_emit`/`control_emit` `failed` by reason including `no_row` (`op:42-51`). Alerts: `CatalogEventsOwedAging` (oldest owed > 300 s for 5 m, critical), `CatalogEventsRefused`, `CatalogEventsIntendedPastLease`, `CatalogEventsFilingDeletedUnread` and `CatalogEventsSentWithoutRow` (`deploy/alerting/rules.yml:179-236`, `:287-292`). |

**Verdict: on purpose (the issue's acceptance line "an alert pages on the oldest").** Neither reference can see an
undelivered event.

## 12. Running a commit to completion when the request is cancelled

| | |
|---|---|
| **Lakekeeper** | `run_to_completion` spawns the post-commit step "so a cancelled request cannot separate a commit from the cache updates and events that follow it" (`LK/service/catalog_store.rs:272-286`). It still loses the event later in the channel (point 2). |
| **Polaris** | Nothing comparable found in the files read. |
| **rask** | The request deadline never cancels a door. It shields it, answers 503 or 500, and lets the door run on (`packages/lakehouse/src/lakehouse/service_app/deadline.py:1-24`, `:72-89`). A door answered 503 is closed to later commits (`lakehouse/process/request_commits.py`), so a kind 3 row it reaches then is refused and published `direct` with no row (`op:55`). A server cancel at shutdown cancels the door (`deadline.py:91-100`). There, kind 1 rolls back with its event, kind 2 is judged, and kind 3 is lost (a data commit's is found by the reconcile). |

**Verdict: on purpose (ADR 0203: never cancel a door).** Kind 3's loss on a hard stop is the stated property of point 1.

## Gaps

- **Head-of-line block across lanes in the relay** (point 8, inferred). In `services/catalog/src/catalog/api/events_relay.py:331-334`, any `TimeoutError` or `BusUnavailableError` on one row stops the whole pass, so a refusing lineage stream holds back owed control rows too. Fix: stop only the topic that failed and go on with the other lane's rows.
  Closed in `d778bff6a`: a lane stops alone and the other lane's rows go on in the same pass
  (`test_one_lanes_outage_holds_back_nothing_of_the_others`).

## Notes (no gap)

- The issue's "Takes" line named Lakekeeper's `FOR UPDATE SKIP LOCKED` claim. The build uses one relay a window and the
  message id instead (point 3). That is sound, but neither `lh624-design.md` nor ADR 0230 §7 records that the issue's
  line was not taken, or why.
- The issue's "Reference answers" cite Lakekeeper `2ee5516c` line numbers (`tasks.rs:614-750`, `catalog_store.rs:271-286`). At `0b7ab284` the pick is `tasks.rs:639-700` and `run_to_completion` is `catalog_store.rs:272-286`. The behaviour is unchanged. The issue's quote that the NATS sink is "lib.rs:83" still holds (`:79-83`).

## Not confirmed, and where I looked

- **A relay tick overlapping the next window's.** Inferred from `packages/lakehouse/src/lakehouse/timers.py`, which claims windows and not leases. Not measured. It would cost duplicates within the dedup window, never loss.
- **The cross-lane block of point 8.** Inferred from `bus.py:535-536` (every `NatsError` becomes `BusUnavailableError`) and `relay:331-334`. Not staged.
- **Whether a client disconnect cancels a door** under the catalog's server. I read only `deadline.py`, which covers the deadline and a server cancel. I did not read uvicorn or Starlette.
- **Lakekeeper metrics for dropped events.** I read only `publisher.rs`, `dispatch.rs` and `queue_metrics.rs`, not the whole tree.
- **Polaris event metrics, and its task executor beyond `tryHandleTask`.** I read `PD/events.md`, the dispatcher, the in-memory buffer listener and its config, the Kafka listener, the `events` DDL, `AtomicOperationMetaStoreManager.dropEntityIfExists` and `loadTasks`, and `TaskExecutorImpl.java:180-214`. I did not read the CloudWatch or OpenTelemetry listeners.
- **Lakekeeper's cross-request event order.** Inferred from `dispatch_inline_or_spawn` and the per-request `sequence-number`. No doc stating it was found.
- **rask's live behaviour.** I took it from the issue's comments (helm revs 163 and 164) and the design's measurements. I ran nothing.
