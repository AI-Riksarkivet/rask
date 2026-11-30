# On-call runbook

Symptom → cause → action for the known failure modes of the Lance-lakehouse estate. Grounded in how this
stack actually fails. The proven rules (`deploy/alerting/rules.yml`) page through the platform's evaluator; in
development the observability fixture's vmalert → Alertmanager evaluates them — note the live vmalert→GreptimeDB
round-trip is still an unrehearsed drill (see [docs/adr/0032-p3b-alerting-rule-logic-proven-hermetically-the-live.md "P3b"](../adr/0032-p3b-alerting-rule-logic-proven-hermetically-the-live.md)). Without an evaluator,
these are found by watching the Perses dashboards (`perses.observability:8080` in development, the observability
fixture's) or a user report — not a page.

## Orientation

- **Services** (FastAPI): `catalog` (REST catalog and write governance), `lineage`
  (OpenLineage intake into the commit feed and edge list, Lance tables in the catalog's `lance_catalog$provenance` namespace;
  the durable `GET /events` log; the relay tick that drains the outbox and forwards to the graph backend), `maintenance` (a NATS work queue its replicas share: each table's pass, the hourly audit with the drift report, the daily scan; and the write-event lane, ADR 0198),
  and the console's static-file server `rask-console`; public `/api/*` reaches the lakehouse through the platform's Gateway on the chart's HTTPRoutes (`chart/templates/route.yaml`), and `/` reaches the console on the chart's HTTPRoute `rask-console` (`chart/templates/console.yaml`). The lakehouse runs no stage and no pipeline: moving data
  between tables is the user's job on their own compute ([ADR 0155](../adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)).
- **Stores**: OpenFGA's Postgres (the platform's; the `rask-postgres` fixture in development),
  the object store (RustFS in development: every Lance table, lineage's provenance tables included, and the registries), `openfga` (authz), the secret store (the openbao
  fixture in development; the platform's Vault or OpenBao in production), `greptimedb` (metrics), `dex` (OIDC).
- **Signals**: Perses panels, `kubectl logs`, and the domain metrics —
  `lineage_events_processed_total{lance_lineage_outcome}` (incl. `dead_lettered`),
  `outbox_depth` / `outbox_oldest_age_seconds` by `lance_outbox_lane` (`lineage`), what the catalog owes the bus
  (`catalog_events_owed_owed`, `catalog_events_owed_oldest_age_seconds`, `catalog_events_owed_refused`,
  `catalog_events_owed_oldest_intended_age_seconds`), the request thread pool
  (`threadpool_busy`, `threadpool_limit`, `threadpool_waiting`), the catalog's bulk writes in flight
  (`catalog_writes_in_flight`), and each bus lane's own: `bus.deliveries` by `lance.bus.consumer` and
  `lance.bus.outcome` (`taken`, `again`, `parked` for a pulled consumer; `taken`, `failed` for the catalog's followed
  control topic), `messaging.process.duration`, and `maintenance.arrivals.settled` by `lance.maintenance.outcome`. A consumer's backlog is
  the bus's own reading: `nats consumer info <stream> <consumer>` shows its pending messages (`num_pending`), the
  deliveries awaiting an acknowledgement (`num_ack_pending`) and its ack floor.
- **First move for any pod issue**: `kubectl get pods -o wide`, then `kubectl logs <pod> --all-containers
  --tail=100` and `kubectl describe pod <pod>` (Events section).

## Symptom index

| Symptom | Jump to |
|---|---|
| Everything returns 503 / auth failures across the board | [OpenFGA down](#openfga-down--503-everywhere) |
| App pods stay `0/1` and restart about every two minutes after a restart/drain | [The secret store sealed](#the-secret-store-sealed--no-app-starts) |
| A pod `CrashLoopBackOff` shortly after boot | [Slow boot / startupProbe](#crashloop-on-boot) |
| lineage `/readyz` = 503 with `"catalog": "unavailable"` in `components`, pod `NotReady` | [Lineage not ready](#lineage-not-ready--catalog-unreachable) |
| A lakehouse pod restarts with exit code 70, a `background_work_ended` CRITICAL line before it | [A process ended itself](#a-process-ended-itself-exit-70) |
| `request_deadline_passed` or `request_panicked` ERROR lines; callers answered 503 code 17 or 500 code 18 | [A request ran past its deadline or panicked](#a-request-ran-past-its-deadline-or-panicked) |
| `lineage_delivery_parked` ERROR logs, or `maintenance_arrival_ended` ERROR logs | [DLQ parking](#dlq-parking--a-delivery-gave-up) |
| `LineageSignatureRefusedForAListedSigner` firing, `lineage_signature_refused` WARN logs | [Lineage refusing a signer's events](#lineage-refusing-a-signers-events) |
| `outbox_depth` sustained > 0, `outbox_oldest_age_seconds` climbing | [Outbox not draining](#outbox-not-draining) |
| `CatalogCommitsReannounced`, `CatalogCommitsUnauthored` or `CatalogCommitReconcileBlocked` firing | [Committed versions re-announced](#committed-versions-re-announced) |
| `CatalogCommitFeedUnreadable` firing, `commit_feed_unreadable` WARN logs, followers of `/management/v1/commit-events` answered 503 | [The commit feed cannot be read](#the-commit-feed-cannot-be-read) |
| `CatalogManifestReclaimFailing` firing, `manifest_reclaim_failed` WARN logs | [A root's namespace index is not reclaimed](#a-roots-namespace-index-is-not-reclaimed) |
| `CatalogDeclarationNotConverging` firing, `declaration_converge_failed` WARN or `declaration_unreadable` ERROR logs | [The estate is not what git declares](#the-estate-is-not-what-git-declares) |
| `LakehouseTimerStopped` firing, `timer_claim_unread` WARN or `timer_work_failed` ERROR logs | [A timer has stopped](#a-timer-has-stopped) |
| `ErasureDerivedAfterRelease` or `ErasureLateDerivedUnwatched` firing | [A table derived from an erased table found after the release](#a-table-derived-from-an-erased-table-found-after-the-release) |
| Catalog reads/writes fail, Lance data unreachable | [Object store down](#object-store-down--data-plane) |
| `LanceObjectStoreThrottled` or `LanceObjectStoreRetriesHigh` firing: writes and passes slow, nothing failing yet | [The object store throttles or retries](#the-object-store-throttles-or-retries) |
| FGA failing across the estate | [Postgres down](#openfgas-postgres-down--fga) |
| A principal door answers 503 code 17 with `Retry-After`; the catalog's `/readyz` 200 `degraded` with `"database": "unavailable"`; `CatalogDatabasePoolExhausted`, `DatabaseCredentialNotRenewed` or `DatabaseCredentialUndated` firing | [The catalog's database unavailable or its pool exhausted](#the-catalogs-database-unavailable-or-its-pool-exhausted) |
| `BusConsumerRetrying` or `MaintenanceArrivalLaneRetrying` firing: a service asking for its bus deliveries again without end | [A subscriber retries without end](#a-subscriber-retries-without-end) |
| `HttpServerMetricsMissing` firing | [No app reports HTTP metrics](#no-app-reports-http-metrics) |
| `HttpServerErrorRatioHigh` or `HttpServerLatencyHigh` firing | [A service answers 5xx or slowly](#a-service-answers-5xx-or-slowly) |
| Any other alert in `deploy/alerting/rules.yml` | [Alerts by name](#alerts-by-name) |

---

## OpenFGA down → 503 everywhere

**Symptom.** Broad 503s: catalog writes and lineage reads all fail at once. Logs show
`authorization service is not available` or FGA check timeouts, and `dependency_unavailable` WARN lines naming
`dependency=openfga`. Within about 10 s every catalog pod goes `NotReady` (its `/readyz` gates on OpenFGA, ADR 0203), so
the Gateway answers callers its own 503 rather than a problem body; the pods are Ready again within about 20 s of OpenFGA
answering. Lineage stays Ready and reports `"openfga": "unavailable"` in its `components`, its doors answering 503 and
its deliveries retrying until OpenFGA answers.

**Cause.** OpenFGA is the authz chokepoint — every governed call `fga_reads.check`s it and **fails closed**. A
single-replica OpenFGA (kind) that is drained/OOMed/rescheduling takes the whole estate down until it
returns. The prod overlay runs 3 replicas + a PDB, which makes this a quorum event, not a total outage.

**Diagnose.** `kubectl get pods -l app.kubernetes.io/name=openfga`; check its datastore is
up — OpenFGA stores tuples in a Postgres (`postgres.externalHost`, or `rask-postgres` in development).

**Act.** Wait for reschedule / scale it back up; if the datastore is the real cause, see
[Postgres down](#openfgas-postgres-down--fga). Never "fix" a fail-closed 503 by disabling auth in prod.

## The secret store sealed → no app starts

**Symptom.** After a node drain / pod restart, app pods stay `0/1`: each start waits about two minutes at "waiting for
application startup", ends on `the secret store gave this process no usable login as its role ...`, and the kubelet
restarts the container, looping.

**Cause.** The platform's store (`openbao.externalAddr`) is sealed or unreachable. Each service logs in to the store
itself **before it serves** and reads its secrets there, fail-closed: its start asks again for about two minutes and
then fails, naming its role (`the secret store gave this process no usable login as its role ...`), so while the store
is sealed every app pod fails its start and is restarted. Unsealing it, and auto-unseal, are the platform's
([[XC-149]]); the dev OpenBao fixture is in memory and never sealed.

**Diagnose.** The store's status from the platform (`bao status` or `vault status` against `openbao.externalAddr`)
→ `Sealed: true`.

**Act.** The platform unseals its store, then each app pod logs in on its next start (the kubelet restarts it by
itself, with a back-off of five minutes at most; `kubectl rollout restart` is sooner). A pod that was already serving
rides through on the secrets it holds and logs in again by itself.

## CrashLoop on boot

**Symptom.** An app pod restarts repeatedly shortly after scheduling; logs show the lifespan never finishing.

**Cause.** The FastAPI lifespan (the secret store login, asked again for about two minutes while the store does not
admit the pod, + FGA provision; on lineage, creating its
provenance tables through the catalog, retried until the catalog answers) runs **before** uvicorn serves. The
`startupProbe` gives 300s for this; if boot exceeds it, a dependency is genuinely stuck — usually the secret store sealed
(above), OpenFGA unreachable, or, for lineage, the catalog (`lineage_provenance_tables_not_ready` WARN lines).

**Diagnose.** `kubectl logs <pod> --previous` for where the lifespan stalls; check OpenBao, OpenFGA and the catalog.

**Act.** Fix the upstream dependency; the pod recovers on its own once boot can complete.

## Lineage not ready → catalog unreachable

**Symptom.** Lineage's `/readyz` returns 503, `status` `unhealthy` with `"catalog": "unavailable"` among its
`components`; the pod goes `NotReady` and is pulled from rotation, and a `dependency_unavailable` WARN line names
`dependency=catalog` (`dependency_answering` follows once it answers again).

**Cause.** Lineage keeps no database: its commit feed and edge list are Lance tables in the catalog's
`lance_catalog$provenance` namespace, read and written through the catalog's doors as lineage's own principal. A background
read of the feed table through the catalog, every 5 s within 5 s (`lakehouse.process.health`, ADR 0203), gates
`/readyz`, which answers from that read's verdict. While it fails, every delivery is asked for again, so the bus keeps the events
for lineage's 16 attempts, 120 s apart, and a delivery still failing on its last is parked where the estate admin can
replay it ([DLQ parking](#dlq-parking--a-delivery-gave-up)). The bus, the secret store, OpenFGA and, where the outbox the relay drains is kept on it, the object
store are reported in `components` the same way and never gate.

**Diagnose.** Catalog pod health and logs; whether the catalog created the provenance namespace at boot (it
retries until it holds, and every failed try is a `provenance_namespace_error` WARN line, with a traceback when the
failure changes, and a `kind`: `outage` for the store, OpenFGA or the catalog's database not answering, `fault` for
anything else, such as a store refusing the catalog's credential or a database refusing the write of the namespace's
retention policy, which a revision missing its grant leaves until the grant is applied; `CatalogEstateNamespacesFaulting` and
`CatalogEstateNamespacesWaitingOnADependency` page on them); a 403 from the catalog means lineage's subject is not among `LANCE_PROVENANCE_WRITERS`
or its projected `rask-catalog` token (`RASK_CATALOG_IDENTITY_TOKEN_FILE`) is not mounted.

**Act.** Restore the catalog; lineage returns to Ready on its own and the bus redelivers. Replay what was parked
meanwhile ([DLQ parking](#dlq-parking--a-delivery-gave-up)).

## DLQ parking → a delivery gave up

**Symptom.** Lineage: `LineageIngestDeadLettering`, with `lineage_delivery_parked` ERROR lines on a lineage pod and
`lineage_events_processed_total{lance_lineage_door="dead_letter", lance_lineage_outcome="dead_lettered"}` rising. The
catalog's control lane: `CatalogControlLaneDroppingEvents`, with `bus.deliveries` at outcome `failed` for consumer
`catalog.control.v1`. The maintenance worker's write-event lane: `MaintenanceArrivalLaneEndingEvents`, with
`maintenance.arrivals.settled` at outcome `ended` and `maintenance_arrival_ended` ERROR lines. A specific event was not
handled after its lane's last attempt.

**Cause.** A pull consumer has no dead letter, so each lane ends a delivery by its own rule:

- Lineage handles a delivery up to 16 times, 120 s apart (`services.lineage.delivery`, 30 minutes: longer than the
  secret-store outage a signer rides, LH-605), and parks it on its last
  attempt, or at once when it refuses a named person who lacks a grant. The park keeps the delivery in the provenance
  namespace's `refusals` table under `dead_letter:<CloudEvent id>` (its feed row's key when its envelope carries no id)
  and ends it on the bus; one whose row the feed
  already holds is kept nowhere and logged at WARNING (`already_recorded` true), not ERROR.
- The catalog's control lane judges an event whose signature keys it cannot read 5 times, 15 s apart, then gives it up;
  for five minutes after such a wait it gives an event whose keys cannot be read up at once.
- The maintenance worker hands an announcement it cannot settle back with a growing delay, and ends it on its
  `maintenance.queue.maxDeliver`-th delivery (10).

**Diagnose.** Lineage's `lineage_delivery_parked` line carries `event_id`, `run_id`, `author` and `reason`; the
library's `delivery_parked` WARNING line beside it names the stream, the consumer, the sequence and the attempt. Trace
the run through lineage's log to the root failure (an authorization service, key store or catalog that did not answer,
or a missing grant). For the catalog, the `catalog_signature_keys_unavailable` WARNING line names the event; for
maintenance, the `maintenance_arrival_ended` line names the subject, the deliveries and the last error.

**Act.** Fix the root cause, then **replay** lineage's parks: the estate admin lists them with
`GET /admin/dlq/parked` and records a run's with `POST /admin/dlq/parked/{run_id}/replay`, which re-presents each kept
delivery through the bus door's own gate and keeps whatever is still refused. Deliberately no auto-requeue:
re-presenting a poison message blind would loop it through the same failure. The catalog's and maintenance's ends need
no replay: a control event is a hint the console re-reads past, and the ended write's table is passed anyway on its
own schedule, at most `maintenance.queue.recheckHours` later. For those two, the alert alone says the lane is failing,
and the cause is in that service's log.

## Lineage refusing a signer's events

**Symptom.** `LineageSignatureRefusedForAListedSigner` fires, with `lineage_signature_refused_total{lance_lineage_reason}`
rising for a reason other than `unsigned` or `signer`, and `lineage_signature_refused` WARN lines on the lineage pod.

**Cause.** Where `RASK_EVENT_SIGNERS` is rendered on it, lineage records a bus or staged event only when a listed signer's
published Ed25519 key verifies its `rask_signature`. A refusal is **acked**: it is not retried, not parked and
never recorded, so the counter and the log line are the only trace. By reason: `kid` — the signer signed with a key its
`signing-public-<identity>` secret does not list (a store that was re-minted under signers that kept the old key, or an
identity that never published); `signature` — the bytes that arrived differ from the bytes signed; `author` / `delegation`
— stamped as a subject the signer may not act for; `uncanonical` / `encoding` / `error` — the event cannot be put in its
canonical form or its signature is not canonical base64url. `unsigned` and `signer` are counted but do not page: no
genuine signer produces either.

**Diagnose.** The log line carries `run_id` (or `dataset` for a catalog change), the claimed `identity` and the `reason`.
Compare the signer's key id with the keys its identity publishes: the store's `signing-public-<identity>`, field `keys`,
current key first, read as any verifier's own account (docs/OPERATORS.md § 6, Reading it back). An outage reads differently: the key list could not
be read, so lineage asks for the delivery again (`lineage_signature_keys_unavailable`) and refuses nothing.

**Act.** A signer whose key is not listed: restart it so it re-resolves its key, and after a store re-mint restart every
signer. Do not add a public key to a list to make events pass unless you know whose key it is; an identity that is being
forged is an incident, and the response is to rotate that identity's key. An event already refused was acked and is not
presented again; it stays on the retained stream (168 h), so a rebuild that re-reads the stream verifies it afresh against
the keys published by then.

## A bus door refusing events

**Symptom.** `MaintenanceArrivalRefusingEvents` or `CatalogControlLaneRefusingEvents`
fires, with `<service>_signature_refused_total` rising for a door and a reason, and `<service>_signature_refused` WARN
lines on that service's pods naming the door, the claimed identity, the event and the reason. Every door x reason
series exists at 0 from the pod's start, so one refusal fires its alert about two minutes later, and the alert resolves
about three minutes after that unless another refusal follows. The catalog's own control lane counts its
refusals in `catalog_signature_refused_total` with a `catalog_signature_refused` WARN line, which `CatalogControlLaneRefusingEvents`
reads.

**Cause.** With `RASK_SIGNATURE_DOORS=enforce`,
the catalog's control lane and the maintenance worker's write-event lane act on a bus event only when
a signer that door allows verifiably signed it: a lineage event against `RASK_EVENT_SIGNERS` and `RASK_EVENT_DELEGATORS`,
a control event against the identities `RASK_CONTROL_SIGNER_ROLES` lists for the role
`lakehouse.events.control_events.control_signer_role` names for its action. A refusal is **acked**: the event drove nothing,
is not retried and is not parked. The reasons read as in § Lineage refusing a signer's events, with two differences. At a
control door, `signer` also means a listed identity signed an action its role does not emit. And here `unsigned` and
`signer` page: every bus publisher signs and no action is exempt, so an unsigned or unlisted event on the bus is a
forgery or a producer that stopped signing.

**Diagnose.** Read the claimed identity off the log line and compare it with the door's lists in the pod's environment.
An identity a list lacks after a chart change is a render defect. `kid` or `signature` from a listed identity reads as
§ Lineage refusing a signer's events. A key list that could not be read is not a refusal: the lane judges the event again
and logs `<service>_signature_keys_unavailable` (the catalog gives the event up after 5 tries 15 s apart, or at once
when it waited that way in the last five minutes; the worker hands it back to the bus with a growing delay).

**Act.** A forged event is an incident: find the pod that published it, and rotate any identity whose key it presented.
A signer that broke: restart it so it re-resolves its key. A refused event is not presented again; a write maintenance
refused to plan is picked up by its table's next scheduled pass.

## Outbox not draining

**Symptom.** `outbox_depth` sustained > 0 and `outbox_oldest_age_seconds` climbing (the "alertable pair" panel), under
`lance_outbox_lane="lineage"`: the lineage outbox, where maintenance stages its lineage events and lineage's relay
drains them. The catalog stages nothing there: its announcements are rows it owes the bus
([Events owed not sent](#events-owed-not-sent)).

**Cause.** An outbox stages each event durably before publishing; its relay drains it. A sustained
non-zero depth means the relay isn't draining — usually the lineage service or NATS is unhealthy. A relay tick that
cannot list its outbox reports no depth at all and fails its timer's turn (`LakehouseTimerFailing`).

**Diagnose.** Lineage pod health + logs; NATS health. A healthy relay drives depth back toward 0. `outbox_drop_failed_total`
rising with the depth means the store refuses a publisher's deletes of events it delivered: nothing is lost, since the
relay re-delivers and drops each copy, but every staged event is delivered twice until the publisher's delete grant on
the outbox prefix is mended.

**Act.** Restore lineage / the bus; the relay re-ingests staged survivors idempotently on recovery.

## Events owed not sent

**Symptom.** `CatalogEventsOwedAging` (critical): `catalog_events_owed_oldest_age_seconds` past 300 s, with
`catalog_events_owed_owed` the rows waiting; or `CatalogEventsRefused` (warning): `catalog_events_owed_refused` above 0;
or `CatalogEventsIntendedPastLease` (warning): `catalog_events_owed_oldest_intended_age_seconds` past 1800 s; or
`CatalogEventsFilingDeletedUnread` (warning): the relay deleted a filing it could not read.

**Cause.** Every control event, lineage marker and write's announcement is a row the catalog owes the bus (ADR 0230 §7),
written with the change it announces (a write's right after its Lance commit) and published by its door once that
commits; the catalog's relay (`catalog-events-relay`, one replica a window) publishes
what the bus did not take, in the order written, under each event's id. A row owed for minutes is a bus that takes
nothing, a relay that does not run, or keys the relay cannot verify a row with. A refused row is one the bus can never
take: too large for it (`oversize`), no control or lineage event (`invalid`), not signed by the catalog's own key (`signature`), or holding an event under another id than its row's (`identity`).
A door that announces a change made in OpenFGA or the object store writes its events `intended` before the change and
marks them owed after it; the relay judges what a door that stopped left once the 15-minute lease has passed, marking
each event owed where its change landed and deleting it where it did not. One intended for 30 minutes is a filing the
relay leaves on every tick: `catalog_events_owed_filings_left_total` by reason, `failed` (a judgement that keeps raising,
logged as `event_owed_filing_unjudged` with its filing, door, target and error) or `at_work` (a drop whose table a door
keeps acting on). While it stands, a trash release of its object answers 409 code 19.

**Diagnose.** The catalog's `events_relay_publish_failed` (the bus's answer), `events_relay_keys_unavailable` (the
catalog cannot read `signing-public-<catalog identity>` from the secret store, so nothing owed is delivered until it
can) and `events_relay_no_bus` logs; `LakehouseTimerStopped` for the relay's timer. A refused row is logged as
`event_owed_refused` with its reason, and listed at `GET /management/v1/events-owed/refused` (the estate admin's
`can_read_parked_events`). A `signature` refusal is a row the catalog did not write: treat it as a forgery
(§ A bus door refusing events). A filing the relay deleted unread, its evidence of a shape this catalog does not
read, is logged as `event_owed_filing_unreadable` and counted in `catalog_events_owed_filings_unreadable_total`: what it
announced is lost, and `ListTables` and `DescribeTable` remain the truth for what changed.

**Act.** Restore the bus or the relay; it publishes every owed row once the bus takes it. A resend inside the stream's
two-minute duplicate window is stored once; with the database away longer than that window, a row sent whose mark was
lost is published again, and a reader keys on `event_id`. Events of one object are not delivered in order: one whose door
publish failed arrives after a later one that went out at once. A door that announces after its change publishes once
and holds no copy while the database is away. A refused row whose cause is fixed is asked for again at
`POST /management/v1/events-owed/{event_id}/retry` (`can_replay_parked_events`), and the next tick sends it; one nobody
will send is ended at `DELETE /management/v1/events-owed/{event_id}`. `CatalogEventsOwedAging` is critical because an
owed row is a change nobody has been told of. An `invalid`, `signature`, `identity`, `oversize` or `duplicate` refusal names its
cause; `duplicate` is an id the stream holds for another event within its window.

## Committed versions re-announced

**Symptom.** `CatalogCommitsReannounced` (warning): the catalog's `commit_reannounced` WARN logs name a table, a
version and an operation. `CatalogCommitsUnauthored` (critical): `commit_unauthored` ERROR logs name a table and
versions.

**Cause.** The commit is the outbox (LH-497). The catalog records the caller it authorized every commit for, a catalog
door's commit names its operation, and the catalog's reconcile timer (`catalog-commit-reconcile`) announces every version older than
`catalog.commitReconcile.graceSeconds` that the catalog's database holds no provenance row of (`rask.provenance`, written
in one transaction with the commit's row of events owed), on each table a door filed a commit for
(`_commit_pending/` on the control root); the walk (`catalog-commit-walk`, every `catalog.commitReconcile.walkPeriodSeconds`)
does the same over every claimed table, and is the one that finds a version committed past every door. A re-announced version is a write whose own
announcement the catalog holds no record of past the grace: lost between its commit and its row of events owed (a
catalog restart mid-write), or published with no row because the database refused the row (`CatalogLineageEmitFailing`
beside it), in which case the stream may hold the event twice under one id and a follower reads it once by that id. A
version whose row is still owed is the relay's (`CatalogEventsOwedAging`), and one whose row was refused waits at the
refused events door; the reconcile counts neither, since the catalog recorded both. An unauthored one is a version the catalog recorded no
author for at that version, whatever `rask.author` or transaction uuid it carries: a manifest finalized past every catalog
door, which only a credential that can write a final manifest can do, or a write Lance committed whose author record
failed just after it landed (a `commit_author_unrecorded` ERROR log names that version, counted on
`catalog.commit_authors.unrecorded`). A version whose transaction cannot be read is counted the same way, and a
`commit_reconcile_unidentified` WARN log names it: no catalog commit leaves one.

**Diagnose.** For a re-announcement, look for a catalog restart or emit failures at the version's commit time; the feed
now holds the version, so a pipeline following `/events` has caught up. For an unauthored version, look first for a
`commit_author_unrecorded` ERROR log naming it: that version is the catalog's own write, whose author record failed, and
needs no incident. Then for a `commit_version` success in the catalog's audit log naming that table and version: that is
a stock client's retry that landed while an earlier attempt of the same commit was still in flight, which the earlier
attempt's record does not match, and it needs no incident either. Otherwise find who could write that table's
`_versions/`: no credential the catalog vends puts a final manifest (ADR 0204), so it is the store's root credential or
the catalog's own identity.

A blocked reconciler (`CatalogCommitReconcileBlocked`, `commit_reconcile_ref_unreadable` ERROR logs) could not read a
retained version or its commit time; it keeps that ref's mark until the read succeeds, so it skips nothing. A
`commit_reconcile_table_unreadable` ERROR log names a table it claims but could not describe, and a
`commit_reconcile_table_failed` one a table whose recorded commits the catalog's database did not answer, so that tick
announced nothing for it; both are retried on the next tick (a table only the walk read is filed for it), and a table gone from the catalog is not one
of them. A `commit_reannounce_failed` ERROR log names a missing version the tick could not open or announce (the store or
the bus did not answer): the alert counts it too, the version stays missing, and the next tick announces it; the tick
goes on with every other version and table. A `commit_pending_unreadable` ERROR log names a table whose filed entries (`_commit_pending/<table uuid>/` on the
control root) do not read: they are kept, and the walk reads the table. A write door answering 503 "did not answer
filing the commit about to be made" means the store refused such an entry, and the door committed nothing.

**Act.** A re-announcement needs nothing further once its cause is understood. An unauthored version is unjudged:
treat it as an incident on the credential that wrote it, and restore the table to the last authored version if its
content is not trusted.

## The commit feed cannot be read

**Symptom.** `CatalogCommitFeedUnreadable` (warning): followers of `GET /management/v1/commit-events` are answered 503
code 17 with `Retry-After`, and the catalog logs `commit_feed_unreadable` WARN lines with the bus's error.

**Cause.** The commit feed reads the commit topic's stream (`LINEAGE`) by sequence on the catalog's own connection to the
bus, one read a page, and the bus did not answer that read: the bus is down, the catalog's connection is away, or the
stream itself is missing.

**Diagnose.** Read the error on the `commit_feed_unreadable` lines; check the catalog's `/readyz` (`"bus"` in
`components`), the bus, and that the stream Job declared `LINEAGE`. A follower loses nothing while the stream keeps its
messages (`nats.streamMaxAgeSeconds`): it polls again from its cursor once the bus answers, and is told to reset only if it
fell behind past the stream's retention.

## The estate is not what git declares

**Symptom.** `CatalogDeclarationNotConverging` (warning) names an object (`project:<id>`, `warehouse:<id>`,
`grant:<object>#<relation>`, `revoke:<object>#<relation>`, `release`, `grants` or `declaration`), and the catalog's
`declaration_converge_failed` WARN logs carry that object and the error, on at least three ticks within fifteen minutes.

**Cause.** The catalog converges the projects, warehouses and service grants the chart's `catalog.declared` values
declare, on its `catalog-declaration-converge` timer (XC-213, ADR 0206). One object's failure leaves every other
object to the same tick, so the alert names exactly what the estate does not hold as declared.

**Diagnose.** The log's error says which:

- `declaration`, with a `declaration_unreadable` ERROR: the mounted file is not a declaration (an id that is no control
  id, a grant naming a person, a rung the object's type does not define, an id declared twice). Nothing is converged
  and nothing is released until it reads. Read it as the pod does:
  `kubectl get configmap <release>-catalog-declaration -o jsonpath='{.data.declaration\.json}'`.
- `warehouse:<id>`: its project is not declared and has no record (404), its bucket is reserved or claimed by another
  project (400, 409), its store failed the probe (400) or could not be probed (503), or its id is registered to another
  project (409).
- `project:<id>` or `warehouse:<id>` with `is being deleted` (409): a delete of it began at its door before git
  declared it, and has not ended (`deleting_by` on its row names who began it). Every tick fails it until that delete
  ends; a delete that died is finished by sending it again, as its starter sent it, and the next tick makes the object
  as git declares it.
- `grant:…`: the object it names has no registry record, or OpenFGA did not answer.
- `revoke:project:<id>#admin`: without the admin git stopped declaring, the project's `admin` would reach no person (the
  admin tuples left are roles nobody is in), so it is never revoked (409). Declare another admin first.

**Act.** Correct the values and let the reconciler apply them; the next tick converges. A store or OpenFGA outage clears
on its own. Never make the declared object at its door instead: a project or warehouse git declares refuses a change
there, and one made by hand before git declared it is taken over as it stands.

## A timer has stopped

**Symptom.** `LakehouseTimerStopped` (warning) names a timer (`catalog-events-relay`, `catalog-erasure-release`,
`catalog-commit-reconcile`, `catalog-commit-walk`, `catalog-branch-trash`, `catalog-manifest-reclaim`,
`catalog-declaration-converge` or `lineage-relay`): the newest window any replica saw claimed began more than three of the timer's periods ago, or every turn
the timer took in fifteen minutes found its claim unreadable.

**Cause.** Each timer is a loop in every replica of its service. Once a window, each replica reads the timer's record
under the control root (`_timers/<timer>.json`) and tries the one conditional write that claims the window; the
replica whose write lands runs the tick (XC-199). A timer stops when no replica can read or write that record. A
read-only window holds every timer on purpose and does not page.

**Diagnose.** In the service's log (`kubectl logs deploy/rask-catalog -c catalog`, or `rask-lineage`):

- `timer_claim_unread` WARN, with the error: the object store did not answer, the service's store session was refused
  (see [Object store down](#object-store-down--data-plane)), or the record does not read as a claim.
- `timer_work_failed` ERROR, with a traceback: the tick itself raises. Its window stays claimed, so this does not page
  here; the tick's own alert does (the outbox, the reconcile, the reclaim, the converge).
- no line at all: the loop is not running. A loop that ends ends its process (exit 70,
  [A process ended itself](#a-process-ended-itself-exit-70)), so look for restarts.

Read the record as the store's operator (`_timers/<timer>.json` in the control bucket): `window` is when the last
claimed window began and `by` the pod that claimed it. The same reading is in the telemetry store without touching the
bucket: `time() - max by (timer) (timer_last_claimed_seconds)` is the age of each timer's newest window, and
`sum by (timer, outcome) (increase(timer_turns_total[15m]))` says how each replica's turns ended. How long a tick
takes is `timer_work_duration_seconds` (a histogram by timer and outcome, recorded by the replica that ran the window):
`histogram_quantile(0.95, sum by (timer, le) (increase(timer_work_duration_seconds_bucket[6h])))` against
`timer_period_seconds` says how much of its period a tick uses as the estate grows.

**Act.** A store outage clears on its own: the first window after it is claimed and run, and every tick is
level-triggered, so nothing is lost but time. A record that does not read as a claim is deleted by an operator at the
store; the next turn makes it again.

## A root's namespace index is not reclaimed

**Symptom.** `CatalogManifestReclaimFailing` (warning) fires, and the catalog's `manifest_reclaim_failed` WARN logs
carry the root and the error, on consecutive ticks.

**Cause.** Every namespace operation writes a root's `__manifest` again as a new version, and only the catalog's
`catalog-manifest-reclaim` tick removes the versions older than `catalog.manifestReclaim.retainSeconds` (LH-251,
ADR 0185). While it fails on a root, that root's index keeps every version again, so a describe or a listing there slows
as the history grows, and a namespace or table dropped there stays readable in the history.

**Diagnose.** The error says which: a store that does not answer, or refuses the catalog's identity a delete under
`<root>/__manifest/` (its canned policy grants `s3:DeleteObject` on every bucket; a platform store may not), a bucket
that no longer exists under a warehouse record, or Lance refusing the index. The tick reports every root it reclaimed
beside it (`manifest_reclaimed`, with `versions_kept`), so the failing root is the one missing there.

**Act.** Restore the store or the grant; the next tick reclaims everything past the retention in one pass. Never run
`cleanup_old_versions` on a live root by hand with a shorter `older_than` than the chart's retention: a catalog
connection that holds a version it removes answers `InternalError` until it is built again.

## A table derived from an erased table found after the release

**Symptom.** `ErasureDerivedAfterRelease` (critical): `erasure_late_derived` ERROR logs on the catalog name an obligation
and table uuids, and `GET /management/v1/erasures` lists them in that obligation's `late_derived`.

**Cause.** A verification names every table whose commits declared the erased table, or a table derived from it, among
their inputs, from the catalog's provenance rows and every input a door declared before a commit
(ADR 0183, ADR 0231). A table reached only after the release, first declared before it, is late: in practice a
declaration whose transaction was still open when the verification read. A release is final, so the subject may stand
in that table.

**Act.** Whoever may erase the listed table records an erasure obligation on it with `follows` naming the released
obligation, and the bring-your-own job erases the subject there.

`ErasureLateDerivedUnwatched` (warning): `erasure_late_derived_unread` ERROR logs name what the watch could not read, a
malformed claim, the store unreachable, or the catalog's database not answering. Until it reads, no late derived
table is found; fix the claim, the store or the database and the next tick finds what it missed.

## Object store down → data plane

**Symptom.** Catalog reads/writes fail; Lance datasets unreadable. Every catalog pod goes `NotReady` while its read of
the control root fails (`dependency_unavailable` naming `dependency=store`), and lineage follows, since its feed is read
through the catalog.

**Cause.** In development the object store is the `rustfs` fixture (`deploy/fixtures/rustfs`, StatefulSet
`rask-rustfs`), a data-plane single point of failure. The production answer is the platform's managed S3
(`objectStore.externalEndpoint` — see
[docs/adr/0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md "P4/P7"](../adr/0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md)).

**Diagnose.** `kubectl get pods -l app.kubernetes.io/component=rustfs`; check its claim
(`data-rask-rustfs-0`) is bound and the node can mount it. The pod is Ready only when `/health/ready` answers on
:9000; liveness answers during startup while every S3 request still gets 503, so judge "back" by readiness.

**Act.** Recover the pod/volume; for prod durability, use the platform's managed S3.

## The object store throttles or retries

**Symptom.** `LanceObjectStoreThrottled` (the store answers 429 or 503 for 15 minutes) or `LanceObjectStoreRetriesHigh`
(over 5% of requests draw a 5xx, 429 or 408 for 15 minutes) fires for a service. Writes, reads and maintenance passes
take longer; few or none fail yet.

**Cause.** Lance's own store client retries those answers and backs off inside the service's store bounds
(`LANCE_STORE_*` on the catalog, `MAINTENANCE_STORE_*` on maintenance), so a store reaching its request limits, or
degrading, shows as latency before it shows as errors.

**Diagnose.** The Storage dashboard (`lance_object_store_*`) by service and operation: which operation is throttled, and
whether the request rate rose before it. In development, the `rustfs` fixture's log and its node's disk; in production,
the platform store's limits for the buckets the estate uses.

**Act.** Lower what drives the load (a bring-your-own job's concurrency, a burst of commits), or raise the store's
limits. If requests begin to fail, see [Object store down](#object-store-down--data-plane).

## OpenFGA's Postgres down → FGA

**Symptom.** Authz fails across the estate (lineage's ingest gate answers `RETRY`, so events stay on the bus),
because this Postgres is OpenFGA's datastore.

**Cause.** In production the Postgres is the platform's (`postgres.externalHost`, or behind the platform's OpenFGA), and
its availability is the platform's. In development it is the `postgres` fixture: one StatefulSet replica on one
volume, with no backup.

**Diagnose.** In development, `kubectl get pods -l app.kubernetes.io/component=postgres`; `pg_isready`; PVC bound?
In production, the platform's Postgres status.

**Act.** Recover the server; OpenFGA reconnects on its own. A restore of its data is the platform's
([RUNBOOK-restore.md](RUNBOOK-restore.md)).

## The catalog's database unavailable or its pool exhausted

**Symptom.** A door that reads a governance record from the catalog's database (the principal doors, and each kind ADR
0230 moves there) answers 503 code 17 with `Retry-After: 5`. Either the catalog's `/readyz` answers 200 `degraded` with
`"database": "unavailable"` in `components` and the catalog logs `dependency_unavailable` naming `database`, or
`CatalogDatabasePoolExhausted` fires. Every other door serves, and a client on the credentials the catalog vended keeps
reading and writing its tables.

**Cause.** Readiness names a database that refuses the catalog's connections: down, failing over, or refusing its login
(a credential expired or revoked before the secret store's next one reached the pod). The alert names a pool whose every
connection is held: `db_client_connection_count{db_client_connection_state="used"}` at `db_client_connection_max`, by
transactions that do not end (a lock a session holds, a slow statement) or by more requests than the pool serves, so
waits for a connection time out (`db_client_connection_timeouts_total`).

**Diagnose.** The `dependency_unavailable` line's `error` says which: a refused connection, a timeout, or an
authentication failure. In development, `kubectl exec rask-postgres-0 -- pg_isready`. For a login,
`kubectl describe externalsecret rask-database-catalog` (its last refresh) and the issued role's `VALID UNTIL` in
`pg_roles`. `db_client_connection_wait_time_seconds` by `error_type` shows how long the catalog's waits for a connection
ended without one, and as what. For the pool, the catalog's sessions: `SELECT pid, usename, state, wait_event_type, now() - xact_start FROM
pg_stat_activity WHERE application_name = 'rask-catalog'` (the readiness read logs in as `rask-catalog-health`).

**`DatabaseCredentialNotRenewed`** comes before any 503: the credential a pool logs in with was issued more than two
refreshes ago (`database_credential_issued_seconds` against `database_credential_refresh_seconds`, by pool, the oldest
replica's), so ESO, the store or the kubelet stopped delivering the next one, and the pool's logins are refused when that
credential's lease ends, about twenty-five minutes after the alert at the chart's defaults. `kubectl describe externalsecret
rask-database-<catalog|maintenance>` shows whether ESO renewed it, and the refresh that failed and why (the store
unreachable, its role or policy refused, its engine not issuing); fix that, and `kubectl annotate externalsecret
rask-database-<consumer> force-sync=$(date +%s) --overwrite` issues the next credential at once. If ESO renewed it and a
pod still reports the old one, the kubelet stopped updating that pod's files: its events say why, and a new pod reads the
current ones. **`DatabaseCredentialUndated`** warns that a pool exports no issue time, so the alert above cannot page
for it: the Secret (`kubectl get secret rask-database-<consumer> -o json | jq '.data | keys'`) or the pod's credential
volume lacks `issued_at`; a release of the chart writes and projects it.

**Act.** Recover the database (the platform's in production; the `postgres` fixture in development): the catalog
reconnects on its own and is never restarted for it, since liveness does not read the database. A refused login heals
with the next credential ESO writes. An exhausted pool: end the session holding connections (`pg_terminate_backend`),
then raise `postgres.catalog.pool.size` or the catalog's replicas when the load is the cause.

## A subscriber retries without end

**Symptom.** `BusConsumerRetrying` (`bus.deliveries` at outcome `again`, by consumer) or
`MaintenanceArrivalLaneRetrying` (`maintenance.arrivals.settled` at outcome `retried`): a service keeps asking for its
bus deliveries again.

**Cause.** The service's handling answers *again* to every delivery, so the bus delivers each one after its lane's delay
instead of moving on. Lineage records each event through the catalog's doors, the maintenance worker's write-event lane
reads each table's claim and puts its pass on the work queue, so a retry this long means a step every message needs is
failing, not one message. A message that never succeeds is parked or ended on its lane's last attempt
([DLQ parking](#dlq-parking--a-delivery-gave-up)).

**Diagnose.** The consumer the alert names is the lane: `lineage-ingest` is lineage's, `maintenance-arrival` the
worker's. `nats consumer info LINEAGE <consumer>` shows the deliveries awaiting an acknowledgement (`num_ack_pending`)
and what waits behind them (`num_pending`). The service's own log at WARNING or ERROR shows the failing step and what it
answered (`delivery_handling_failed` for a handling that raised or ran past its bound). Then the dependency it names:
[OpenFGA down](#openfga-down--503-everywhere), [Object store down](#object-store-down--data-plane),
[Lineage not ready](#lineage-not-ready--catalog-unreachable).

**Act.** Restore the dependency; the redeliveries then succeed and the retries stop. What was parked meanwhile is under
[DLQ parking](#dlq-parking--a-delivery-gave-up).

## No app reports HTTP metrics

**Symptom.** `HttpServerMetricsMissing` (critical): no `http_server_request_duration_seconds_count` series has arrived for
15 minutes, so `HttpServerErrorRatioHigh` and `HttpServerLatencyHigh` cannot fire.

**Cause.** Usually the telemetry path rather than the apps: the platform's OTLP gateway at
`observability.export.endpoint` is down, refuses the services' tokens, or cannot write its store (ADR 0215). Every app
down at once would do it too, and the other alerts would say so.

**Diagnose.** An app's pod names the gateway in `OTEL_EXPORTER_OTLP_ENDPOINT`. In development the gateway is the
observability fixture's Collector: `kubectl -n observability get deploy otel-collector`, and its log for refusals and
export errors (`kubectl -n observability logs deploy/otel-collector`). A 401 there is a token the gateway refused: check
that the app's pod mounts the file its `RASK_OTLP_TOKEN_FILE` names and that the token's audience is
`observability.identity.audience` (the gateway's `identity.audience`). After the cluster's ServiceAccount signing key
rotates, the development gateway refuses every token until it restarts, since it reads the issuer's keys at start. On
a platform, the gateway's own runbook takes over.

**Act.** Restore the gateway or its export. The apps keep serving meanwhile; only their telemetry is lost.

## A process ended itself (exit 70)

**Symptom.** A catalog, lineage or maintenance container restarts with exit code 70 (`kubectl get pod` shows a restart,
`kubectl describe` the last state's exit code), and its log ends with a `background_work_ended` CRITICAL line naming the
`loop` and the traceback of what ended it.

**Cause.** Every background loop of a lakehouse process (a key refresh, the store session, a health read, maintenance's
task, schedule and store-event loops) runs under a supervisor, and one that ends while the process serves ends the
process, so Kubernetes starts the container again instead of leaving a Ready pod that does nothing (ADR 0203). A loop
ends only on a fault no loop handles: the store, the bus and the identity provider failing are each waited out inside
their loop.

**Diagnose.** `kubectl logs <pod> --previous`: the `loop` the line names and its traceback. The process gives its
records 3 s at most to reach the OTLP gateway before it ends, and a maintenance worker holding a task only what its lease
leaves, so a line missing from the store is still in the container's previous log. A pylance panic inside one
maintenance pass is not this: it fails that task alone (`maintenance.tasks.retried`, then `ended`). A maintenance
worker also ends itself when it can no longer hold its task alone, each with a CRITICAL line of its own:
`maintenance_task_lost` (the bus stopped answering its heartbeat), `maintenance_claim_lost`, `maintenance_task_hung`
(a pass past twice its bound) and `maintenance_drain_outrun`. A `background_work_ended` naming `maintenance-tasks` with
`ClaimsBucketMissingError` is a bus that holds no `MAINTENANCE_CLAIMS` bucket, which the chart's stream Job declares.

**Act.** A restart that holds is the repair. One that repeats is a defect in the named loop: file it with the traceback.
A missing claims bucket is declared again by the stream Job: `make k3s-up` on the dev estate, the release's upgrade in
production.

## A request ran past its deadline or panicked

**Symptom.** `request_deadline_passed` ERROR lines, callers answered 503 code 17 ("its outcome is unknown"), then a
`request_past_its_deadline_finished`, `_failed` or `_cancelled` line for the same path; or `request_panicked` ERROR
lines with a native traceback, callers answered 500 code 18.

**Cause.** A door with no answer begun after `requestDeadlineSeconds` (300 s per service, chart values) is answered
and left to run to its commit or its undo, never cancelled, since a cancelled door would skip the undo of its
half-done work (ADR 0203). A panic is a native library (pylance, pyarrow) failing inside one request; the process
serves on.

**Diagnose.** The path the lines name, and the door's own logs between them; for a deadline, what the door waited on
(a store or OpenFGA that answers slowly shows in [A service answers 5xx or slowly](#a-service-answers-5xx-or-slowly)).

**Act.** A caller answered 503 code 17 reads what the request changes before retrying it. A panic that repeats on one
table is a defect to file with the traceback and the table's version.

## A service answers 5xx or slowly

**Symptom.** `HttpServerErrorRatioHigh` (critical: more than 5% of one service's responses are 5xx for 10 minutes),
or `HttpServerLatencyHigh` (warning: one service's p95 is above 5 s for 15 minutes; a
maintenance pass that runs long is `MaintenancePassesOverran`, § Alerts by name), or `RequestThreadPoolExhausted`
(warning: blocking calls have waited for a thread of one service's request pool for 5 minutes).

**Cause.** A dependency of that service is failing or slow: every governed door asks OpenFGA, every data door reads the
object store, lineage records through the catalog, and a pod whose secret store is sealed cannot finish booting.

**Diagnose.** The alert's `service_name` names the service. Its log at ERROR shows the failing door and the problem+json
it answered (`status`, `code`). Then its readiness (`kubectl get pods`) and the dependency's section:
[OpenFGA down](#openfga-down--503-everywhere), [Object store down](#object-store-down--data-plane),
[Lineage not ready](#lineage-not-ready--catalog-unreachable),
[The secret store sealed](#the-secret-store-sealed--no-app-starts).

**Act.** Restore the dependency.

## Alerts by name

Each alert below is read from its rule in `deploy/alerting/rules.yml`; the rule's own description carries the detail.
Every log line named is in the service's container log (`kubectl logs deploy/rask-<service> -c <service>`; maintenance's
is `kubectl logs deploy/rask-maintenance-worker -c worker`).

**Lineage outbox** (see also [Outbox not draining](#outbox-not-draining)):

- `LineageOutboxNotDraining` (critical): staged events exist and the relay has drained or refused none for 15 minutes.
  First check: lineage's pod and log, then the bus.
- `LineageOutboxBacklogAging` (warning): the oldest staged event is older than 300 s while nothing is refused. First
  check: the relay tick's log on lineage, and whether the `lineage-relay` timer still claims its windows
  (`LakehouseTimerStopped`, `timer_claim_unread` on lineage).
- `LineageOutboxEventsRefused` (warning): the relay refused staged events (no grant for their author, no signature a
  listed signer's key verifies, or nothing a grant could repair) and recorded each in the refusals table before retiring
  it. Not retryable: the outbox door of `lineage_events_processed_total` gives each one's class; check the producer's
  grant or key, or whether the event should have been staged.
- `OutboxStagingFailing` (warning): a lane's outbox stage fails, so events reach the bus with no durable copy. First
  check: the producer's log for the stage error, then the object store.
- `OutboxPublishFailing`, `OutboxDropFailing`, `OutboxEventsStranded` (warnings, by `lance_outbox_lane`): a lane's
  publishes fail and its events wait staged; the store refuses deletes of delivered events, which are delivered again;
  the relay fails on staged events tick after tick. First check: the bus, then the store, then the relay's log.
- `OutboxPoisonDropped` (warning): a relay discarded a staged object it can never deliver. First check: the
  `lineage_outbox_poison_dropped` log for the object and who wrote it.
- `CatalogEventsOwedAging` (critical), `CatalogEventsRefused` (warning): the catalog has owed an event to the bus for
  five minutes, a control event or a write's announcement, or holds events the bus refused. See
  [Events owed not sent](#events-owed-not-sent).
- `CatalogLineageEmitFailing` (warning): a write's announcement did not reach the bus when it was announced
  (`lance.catalog.reason`: `publish`, `unsigned` or `derive`; `lance.catalog.staged`: whether a row of events owed holds
  it for the relay). First check: the bus, then the catalog's `lineage_publish_failed` and
  `lineage_emit_withheld_unsigned` logs; one no row holds is found by the commit reconcile.
- `ControlEventsLost` (critical): a service could not publish control events that nothing holds (it could not sign
  them, or the bus refused them and no row of events owed holds them). First check: the service's readiness (its
  signing key), the bus, and the `control_emit_withheld_unsigned` and `control_publish_failed` logs.
- `ControlEmitFailing` (warning): control emits have failed at the bus for 15 minutes and wait as rows of events owed.
  First check: the bus.
- `MaintenanceLineageEventsLost` (critical): a maintenance pass's lineage event did not reach the bus and no outbox
  holds it (`lance.maintenance.staged=false`), so lineage's feed does not record that pass. First check: the worker's
  `maintenance_event_withheld_unsigned` or `maintenance_publish_failed` log, then the bus.
- `MaintenanceLineageEmitFailing` (warning): a maintenance pass's lineage event did not reach the bus
  (`lance.maintenance.reason`: `unsigned` or `publish`; `lance.maintenance.staged`: whether the outbox holds it). First
  check: the worker's `maintenance_event_withheld_unsigned` or
  `maintenance_publish_failed` log, then the bus.
- `LakehouseTimerSlow` (warning): one run of a timer's work has averaged more than half the timer's period over an hour, for 30 minutes. First check: `timer_work_duration_seconds` by timer against `timer_period_seconds`, and the service's CPU; [A timer has stopped](#a-timer-has-stopped) names the series.
- `LakehouseTimerFailing` (warning): a timer's work has raised on every window a replica claimed, none returning, for 20 minutes. First check: the
  service's `timer_work_failed` log.
- `LineageForwardStalled`, `LineageForwardRefused` (warnings): the forwarder cannot reach the graph backend, or the
  backend refused events. First check: the backend, then lineage's `lineage_forward_stalled` and
  `lineage_forward_event_refused` logs.
- `CatalogCommitAuthorsUnrecorded` (warning): the catalog could not record who committed a version. First check: the
  `commit_author_unrecorded` log and the control root's store.
- `BusConsumerUnreachable` (critical): the bus refuses every ask for a consumer or a followed subject, so its lane takes
  nothing. First check: the chart's stream Job's last run (a consumer or stream it did not converge), then the bus.
- `BusPublishRefused` (warning): an event was built past the bus's claim-check size and refused unsent. First check: the
  publisher's `lineage_publish_failed` or `control_publish_failed` log.

**Lineage ingest** (see also [DLQ parking](#dlq-parking--a-delivery-gave-up)):

- `LineageIngestRefusingProvenance` (warning): a run's author lacks the rung its operation needs on the tables it
  names; `lance_lineage_door` says whether it came on the bus (parked in the refusals table), at the HTTP door (answered 403) or
  from the outbox drain (kept in the refusals table). First check: lineage's refusal log lines for the author and the
  table, then that author's grants.
- `LineageIngestDiscardingUnrepairable` (warning): events that can never be recorded (no parse, no author, another
  subject's run, or only ungoverned outputs) are acked on the bus, kept in the refusals table from the outbox, and
  counted by door. First check: which producer publishes or stages them.

**Timers** (see also [A timer has stopped](#a-timer-has-stopped)):

- `LakehouseTimerStopped` (warning): a timer of the catalog or lineage has claimed no window for three of its periods
  and no read-only window holds it, so its tick runs on no replica. First check: the service's `timer_claim_unread` WARN
  lines (the object store, or the service's session at it), then `timer_work_failed` for a tick that raises.

**Catalog:**

- `CatalogDatabasePoolExhausted` (critical): the catalog's database pool has given requests no connection within its
  acquire timeout for 10 minutes, each answered 503. First check:
  [The catalog's database unavailable or its pool exhausted](#the-catalogs-database-unavailable-or-its-pool-exhausted).
- `CatalogWritesShedSustained` (warning): bulk Arrow-IPC writes answered 429 for 15 minutes. First check: the catalog's
  write load; then scale its replicas or raise `LANCE_MAX_CONCURRENT_WRITES`, watching pod memory.
- `CatalogListingLoadReachedInteractiveFrequency` (warning): namespace, table or warehouse listing above 1 request/s for
  30 minutes. Nothing is broken: re-read the per-route rates against ADR 0217's parked query store (decision 3).
- `CatalogEstateNamespacesFaulting` (warning): the catalog's estate-namespaces task has failed every try for 10 minutes
  on a fault no wait clears; `CatalogEstateNamespacesWaitingOnADependency` (warning): for 30 minutes on the store or
  OpenFGA not answering. The catalog keeps serving; where the provenance namespace exists nothing else is affected,
  and on a fresh estate lineage restarts until it exists (its boot waits 120 s for its tables). First check: the
  catalog's `provenance_namespace_error` lines (see [Lineage not ready](#lineage-not-ready--catalog-unreachable)).
- `CommittedFilesUnrecorded` (warning): a one-call commit's added files could not be recorded on the control root, so
  maintenance never checks them. First check: the `committed_files_unrecorded` ERROR line (location, version, the
  store's error), then the object store.

**A table's files and format:**

- `CommittedFileOverwritten` (critical): a table's pass found a committed file whose ETag or size changed, so readers
  are served bytes no commit wrote. First check: the `committed_file_overwritten` ERROR line (table uuid, path, both
  ETags); restore the noncurrent object version and find the writer in the store's access log.
- `LanceMixedDataFileVersions` (critical): a pass found a table carrying reader flag 256 (mixed data file versions),
  which no Lance operation removes. First check: the `maintenance_dataset_outcome` records with
  `mixed_data_file_versions` true, and the writer that appended at another `data_storage_version`.

**Maintenance's work queue** (ADR 0198):

- `MaintenanceTaskMetricsMissing` (critical): no `maintenance_tasks_completed_total` series at all. First check:
  whether a maintenance pod runs, then its OTLP export.
- `MaintenanceQueueStalled` (critical): tasks wait on MAINTENANCE_TASKS and no delivery has awaited an acknowledgement
  for ten minutes, so no worker replica is pulling. First check: that the `maintenance-worker` pods run and are ready (a
  worker whose signing key is unresolved takes no task), then their `maintenance_bind_failed` and
  `maintenance_bus_unanswered` WARNING lines.
- `MaintenanceTaskAging` (warning): the oldest message on MAINTENANCE_TASKS is over six hours old, of the 24 the stream
  keeps it. First check: `maintenance_queue_waiting` and `maintenance_queue_ack_pending` for `lance_maintenance_consumer`
  `maintenance-worker`, and `maintenance_passes_overran_total`.
- `MaintenanceAuditNotCompleting` (critical): no hourly audit has completed in two hours. First check:
  `maintenance_tasks_ended_total` and `maintenance_passes_overran_total` for `lance_maintenance_kind` `audit`, and the
  `maintenance_task_retried` lines.
- `MaintenanceScanNotCompleting` (warning): no daily scan has completed in 26 hours, so no orphan scan, listing floor or
  trash purge ran. First check: the same two counters for kind `scan`.
- `MaintenanceTasksEnded` (warning): a task failed or outlived its worker on every one of its
  `maintenance.queue.maxDeliver` deliveries and was ended. First check: the `maintenance_task_ended` ERROR line (subject,
  last error); kind `unreadable` is a message no task parses.
- `MaintenancePassesOverran` (warning): a task has run past `maintenance.queue.maxPassSeconds`; at twice that its
  replica exits and the task is delivered again. First check: the `maintenance_task_overran` ERROR line (subject, how
  long it has run).
- `MaintenanceDatasetsFailing` (warning): a table's pass could not complete, and is retried every
  `maintenance.queue.retrySeconds`. First check: the breakdown by `error.type`, then the `maintenance_dataset_outcome`
  log line for the table.
- `MaintenanceRefusalsRising` (warning): more than half of the tables passed in an hour were refused, usually by a
  manifest flag the supported-flag list does not know after a pylance upgrade. First check: the refusal reasons in
  `maintenance_dataset_outcome`.
- `MaintenanceQueueUnsampled` (warning): the bus does not answer the worker's sampler about a stream or a durable
  consumer. First check: the chart's stream Job's last run, then the bus.
- `MaintenanceBasesUnrecorded`, `MaintenanceTrashPurgeRefused`, `MaintenanceOrphansStranded`,
  `MaintenanceOrphanChecksFailing` (warnings): a table declares a base nothing sanctions; the purge refused expired
  records; a table holds unreferenced files above its listing floor; orphan checks could not finish. First check: the
  `maintenance_unrecorded_base`, `trash_purge_refused` and `maintenance_orphan_check` logs.
- `MaintenanceTableParked` (warning): maintenance of a table has been parked in the last day, so its
  versions are not reclaimed. First check: `lance_maintenance_refused_by` — `vend_denied` (403: no `can_maintain` on the id, or a stale
  `lineage.dataset_id` stamp) or `table_not_governed` (404); the `maintenance_vend_denied` and
  `maintenance_table_not_governed` WARNING lines name the dataset.
- `MaintenanceDriftRising` (warning): a drift category of the hourly audit's report grew in two hours, so something is
  producing it now; a gating category also blocks the trash purge. First check: the `reconcile_drift` log line for the
  category, which names the objects.
