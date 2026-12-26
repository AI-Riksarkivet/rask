# On-call runbook

Symptom → cause → action for the known failure modes of the Lance-lakehouse estate. Grounded in how this
stack actually fails. The proven rules (`deploy/alerting/rules.yml`) page through the platform's evaluator; in
development the observability fixture's vmalert → Alertmanager evaluates them. `make alert-rules-drill` replays every
rule against a real GreptimeDB, which proves the engine accepts it. Without an evaluator,
these are found by watching the Perses dashboards (`perses.observability:8080` in development, the observability
fixture's) or a user report — not a page.

## Orientation

- **Services** (FastAPI): `catalog` (REST catalog and write governance; it keeps provenance as rows in its database,
  answers a table's lineage and serves the commit feed, ADR 0231), `maintenance` (a NATS work queue its replicas share: each table's pass, the hourly audit with the drift report, the daily scan; and the write-event lane, ADR 0198),
  and the console's static-file server `rask-console`; public `/api/*` reaches the lakehouse through the platform's Gateway on the chart's HTTPRoutes (`chart/templates/route.yaml`), and `/` reaches the console on the chart's HTTPRoute `rask-console` (`chart/templates/console.yaml`). The lakehouse runs no stage and no pipeline: moving data
  between tables is the user's job on their own compute ([ADR 0155](../adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)).
- **Stores**: the Postgres (the platform's; the `rask-postgres` fixture in development), which holds OpenFGA's tuples and
  the catalog's database (its registries, governance records and provenance, ADR 0230),
  the object store (RustFS in development: every Lance table), `openfga` (authz), the secret store (the openbao
  fixture in development; the platform's Vault or OpenBao in production), `greptimedb` (metrics), `dex` (OIDC).
- **Signals**: Perses panels, `kubectl logs`, and the domain metrics —
  what the catalog owes the bus
  (`catalog_events_owed_owed`, `catalog_events_owed_oldest_age_seconds`, `catalog_events_owed_refused`,
  `catalog_events_owed_oldest_intended_age_seconds`), the request thread pool
  (`threadpool_busy`, `threadpool_limit`, `threadpool_waiting`), the catalog's bulk writes in flight
  (`catalog_writes_in_flight`), and each bus lane's own: `bus.deliveries` by `lance.bus.consumer` and
  `lance.bus.outcome` (`taken`, `failed` for the catalog's followed control topic), `messaging.process.duration`, and
  `maintenance.arrivals.settled` by `lance.maintenance.outcome`. A consumer's backlog is
  the bus's own reading: `nats consumer info <stream> <consumer>` shows its pending messages (`num_pending`), the
  deliveries awaiting an acknowledgement (`num_ack_pending`) and its ack floor.
- **First move for any pod issue**: `kubectl get pods -o wide`, then `kubectl logs <pod> --all-containers
  --tail=100` and `kubectl describe pod <pod>` (Events section).

## Symptom index

| Symptom | Jump to |
|---|---|
| Everything returns 503 / auth failures across the board | [OpenFGA down](#openfga-down--503-everywhere) |
| App pods stay `0/1` and restart about every two minutes after a restart/drain | [The secret store sealed](#the-secret-store-sealed--no-app-starts) |
| Creates, inserts, queries and counts answer 503 code 17 or 500 code 18 while describes and lists serve; `CatalogRowsPodsNotAnswering` firing | [The rows pods do not answer](#the-rows-pods-do-not-answer) |
| A pod `CrashLoopBackOff` shortly after boot | [Slow boot / startupProbe](#crashloop-on-boot) |
| `CatalogEstateWarehouseFaulting` or `CatalogEstateWarehouseWaitingOnADependency` firing | [The estate warehouse's row is not made](#the-estate-warehouses-row-is-not-made) |
| A lakehouse pod restarts with exit code 70, a `background_work_ended` CRITICAL line before it | [A process ended itself](#a-process-ended-itself-exit-70) |
| `request_deadline_passed` or `request_panicked` ERROR lines; callers answered 503 code 17 or 500 code 18 | [A request ran past its deadline or panicked](#a-request-ran-past-its-deadline-or-panicked) |
| `maintenance_arrival_ended` ERROR logs, or `CatalogControlLaneDroppingEvents` firing | [A delivery gave up](#a-delivery-gave-up) |
| `MaintenanceLineageEventsLost` firing | [Maintenance run reports lost](#maintenance-run-reports-lost) |
| `CatalogCommitsReannounced`, `CatalogCommitsUnauthored` or `CatalogCommitReconcileBlocked` firing | [Committed versions re-announced](#committed-versions-re-announced) |
| `CatalogCommitFeedUnreadable` firing, `commit_feed_unreadable` WARN logs, followers of `/management/v1/commit-events` answered 503 | [The commit feed cannot be read](#the-commit-feed-cannot-be-read) |
| `CatalogManifestReclaimFailing` firing, `manifest_reclaim_failed` WARN logs | [A root's namespace index is not reclaimed](#a-roots-namespace-index-is-not-reclaimed) |
| `CatalogNameStepUnsettled` firing, `name_step_not_settled` ERROR logs | [A table's owed name step is not settled](#a-tables-owed-name-step-is-not-settled) |
| `CatalogDeclarationNotConverging` firing, `declaration_converge_failed` WARN or `declaration_unreadable` ERROR logs | [The estate is not what git declares](#the-estate-is-not-what-git-declares) |
| `LakehouseTimerStopped` firing, `timer_claim_unread` WARN or `timer_work_failed` ERROR logs | [A timer has stopped](#a-timer-has-stopped) |
| `ErasureDerivedAfterRelease` or `ErasureLateDerivedUnwatched` firing | [A table derived from an erased table found after the release](#a-table-derived-from-an-erased-table-found-after-the-release) |
| Catalog reads/writes fail, Lance data unreachable | [Object store down](#object-store-down--data-plane) |
| `LanceObjectStoreThrottled` or `LanceObjectStoreRetriesHigh` firing: writes and passes slow, nothing failing yet | [The object store throttles or retries](#the-object-store-throttles-or-retries) |
| FGA failing across the estate | [Postgres down](#openfgas-postgres-down--fga) |
| A principal door answers 503 code 17 with `Retry-After`; the catalog's `/readyz` 200 `degraded` with `"database": "unavailable"`; `CatalogDatabasePoolExhausted`, `DatabaseCredentialNotRenewed` or `DatabaseCredentialUndated` firing | [The catalog's database unavailable or its pool exhausted](#the-catalogs-database-unavailable-or-its-pool-exhausted) |
| `MaintenanceArrivalLaneRetrying` or `BusConsumerUnreachable` firing: a service asking for its bus deliveries, or reading a followed subject, again without end | [A subscriber retries without end](#a-subscriber-retries-without-end) |
| `LakehouseResourcesNotReady` firing, or Argo CD shows a tenant Degraded | [A tenant resource is not Ready](#a-tenant-resource-is-not-ready) |
| `HttpServerMetricsMissing` firing | [No app reports HTTP metrics](#no-app-reports-http-metrics) |
| `HttpServerErrorRatioHigh` or `HttpServerLatencyHigh` firing | [A service answers 5xx or slowly](#a-service-answers-5xx-or-slowly) |
| Any other alert in `deploy/alerting/rules.yml` | [Alerts by name](#alerts-by-name) |

---

## OpenFGA down → 503 everywhere

**Symptom.** Broad 503s: catalog reads and writes all fail at once. Logs show
`authorization service is not available` or FGA check timeouts, and `dependency_unavailable` WARN lines naming
`dependency=openfga`. Within about 10 s every catalog pod goes `NotReady` (its `/readyz` gates on OpenFGA, ADR 0203), so
the Gateway answers callers its own 503 rather than a problem body; the pods are Ready again within about 20 s of OpenFGA
answering.

**Cause.** OpenFGA is the authz chokepoint — every governed call `fga_reads.check`s it and **fails closed**. A
single-replica OpenFGA (kind) that is drained/OOMed/rescheduling takes the whole estate down until it
returns. The production overlay runs none (`openfga.enabled: false`): there OpenFGA is the platform's, at
`auth.fgaApiUrl`, and its replicas are the platform's to keep.

**Diagnose.** In production, the platform's OpenFGA. Where the chart runs it,
`kubectl get pods -l app.kubernetes.io/name=openfga`, then its datastore: it stores tuples in a Postgres
(`postgres.externalHost`, or `rask-postgres` in development).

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
admit the pod, + FGA provision) runs **before** uvicorn serves. The
`startupProbe` gives 300s for this; if boot exceeds it, a dependency is genuinely stuck — usually the secret store sealed
(above) or OpenFGA unreachable.

**Diagnose.** `kubectl logs <pod> --previous` for where the lifespan stalls; check OpenBao and OpenFGA.

**Act.** Fix the upstream dependency; the pod recovers on its own once boot can complete.

## The estate warehouse's row is not made

**Symptom.** `CatalogEstateWarehouseFaulting` (warning: every try has failed for 10 minutes on a fault no wait clears)
or `CatalogEstateWarehouseWaitingOnADependency` (warning: every try has failed for 30 minutes on a dependency that did
not answer), counted on `catalog_estate_warehouse_failed_total` by `lance_catalog_kind`, with a WARN line from the
catalog's boot task on every failed try.

**Cause.** At each replica's start the catalog's boot task gives the estate's own warehouse its row in the directory
catalog of the estate's own root ([[LH-593]]): every name beneath a warehouse begins with its id, and the directory
catalog refuses a namespace whose parent has no row. The task retries every failed try with a doubling wait capped at
60 s and never ends the replica, which is Ready and serving meanwhile (ADR 0203). The task touches the object store
alone. The kind is `outage` when the store or its credential did not answer, and `fault` for anything else: a store
refusing the catalog's credential, a missing bucket, a record no reader can parse, a defect.

**Diagnose.** The task's WARN line carries the error, its type and its `kind`, with a traceback on the first failure and
on each change of type or kind. For an `outage`, the object store's own section:
[Object store down](#object-store-down--data-plane).

**Act.** Restore the dependency or correct the fault; the next try makes the row, and the task ends.

## A delivery gave up

**Symptom.** The catalog's control lane: `CatalogControlLaneDroppingEvents`, with `bus.deliveries` at outcome `failed`
for consumer `catalog.control.v1`. The maintenance worker's write-event lane: `MaintenanceArrivalLaneEndingEvents`, with
`maintenance.arrivals.settled` at outcome `ended` and `maintenance_arrival_ended` ERROR lines. A specific event was not
handled after its lane's last attempt.

**Cause.** A pull consumer has no dead letter, so each lane ends a delivery by its own rule:

- The catalog's control lane judges an event whose signature keys it cannot read 5 times, 15 s apart, then gives it up;
  for five minutes after such a wait it gives an event whose keys cannot be read up at once.
- The maintenance worker hands an announcement it cannot settle back with a growing delay, and ends it on its
  `maintenance.queue.maxDeliver`-th delivery (10).

**Diagnose.** For the catalog, the `catalog_signature_keys_unavailable` WARNING line names the event; for maintenance,
the `maintenance_arrival_ended` line names the subject, the deliveries and the last error.

**Act.** Fix the root cause. Neither end needs a replay: a control event is a hint the console re-reads past, and the
ended write's table is passed anyway on its own schedule, at most `maintenance.queue.recheckHours` later. The alert
alone says the lane is failing, and the cause is in that service's log.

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
a signer that door allows verifiably signed it with the published Ed25519 key its `rask_signature` names
([LINEAGE.md](../LINEAGE.md#signed-events-the-rask_signature-facet)): a commit event against `RASK_EVENT_SIGNERS` and `RASK_EVENT_DELEGATORS`,
a control event against the identities `RASK_CONTROL_SIGNER_ROLES` lists for the role
`lakehouse.events.control_events.control_signer_role` names for its action. A refusal is **acked**: the event drove nothing,
is not retried and is not parked. By reason: `kid` — the signer signed with a key its `signing-public-<identity>` secret
does not list (a store that was re-minted under signers that kept the old key, or an identity that never published);
`signature` — the bytes that arrived differ from the bytes signed; `author` / `delegation` — stamped as a subject the
signer may not act for; `uncanonical` / `encoding` / `error` — the event cannot be put in its canonical form or its
signature is not canonical base64url; `signer` — an identity the door's list lacks, or, at a control door, a listed
identity that signed an action its role does not emit; `unsigned` — no signature at all. Every reason pages: every bus
publisher signs and no action is exempt, so an unsigned or unlisted event on the bus is a forgery or a producer that
stopped signing.

**Diagnose.** Read the claimed identity off the log line and compare it with the door's lists in the pod's environment.
An identity a list lacks after a chart change is a render defect. For `kid` or `signature` from a listed identity,
compare the signer's key id with the keys its identity publishes: the store's `signing-public-<identity>`, field `keys`,
current key first, read as any verifier's own account (docs/OPERATORS.md § 6, Reading it back). A key list that could not be read is not a refusal: the lane judges the event again
and logs `<service>_signature_keys_unavailable` (the catalog gives the event up after 5 tries 15 s apart, or at once
when it waited that way in the last five minutes; the worker hands it back to the bus with a growing delay).

**Act.** A forged event is an incident: find the pod that published it, and rotate any identity whose key it presented.
A signer that broke: restart it so it re-resolves its key, and after a store re-mint restart every signer. Do not add a
public key to a list to make events pass unless you know whose key it is. A refused event is not presented again; a write
maintenance refused to plan is picked up by its table's next scheduled pass.

## Maintenance run reports lost

**Symptom.** `MaintenanceLineageEventsLost` (warning):
`maintenance_lineage_emit_failed_total` rose, by `lance.maintenance.reason`, with the worker's
`maintenance_event_withheld_unsigned` or `maintenance_event_unowed` log lines naming the table.

**Cause.** Maintenance publishes nothing itself: it signs each run report (`expire_versions`, COMPLETE or FAIL) and
writes it as a row of `rask.events_owed`, which the catalog's relay verifies and publishes
([ADR 0230](../adr/0230-the-catalogs-governance-records-live-in-postgres.md) §9). A purge's control event is not among
them: the catalog writes its row with the end of the trash record. A report no row holds is lost:
`unsigned` means the worker had no signing key or no canonical form for the report, `no_row` that the catalog's database
refused the insert or did not answer it (a commit with no answer may have landed, and the relay then sends it). The run
itself happened and is recorded on `lance.audit`, and a failing pass keeps paging on the maintenance metrics
(`MaintenanceDatasetsFailing`). A row written and not sent is the relay's ([Events owed not sent](#events-owed-not-sent)).

**Diagnose.** The worker's log lines say which reason. For `unsigned`, the worker's readiness and its signing key; for
`no_row`, the catalog's database and maintenance's grant on `rask.events_owed` (`INSERT (event_id, topic, body, state)`,
revision 0023).

**Act.** Restore the signing key or the database. A lost report is not sent again.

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
take: too large for it (`oversize`), no control or lineage event (`invalid`), not signed by the role its event names (`signature`), holding an event under another id than its row's (`identity`), or under an id the stream holds another event for (`duplicate`).
A door that announces a change made in OpenFGA or the object store writes its events `intended` before the change and
marks them owed after it; the relay judges what a door that stopped left once the 15-minute lease has passed, marking
each event owed where its change landed and deleting it where it did not. One intended for 30 minutes is a filing the
relay leaves on every tick: `catalog_events_owed_filings_left_total` by reason, `failed` (a judgement that keeps raising,
logged as `event_owed_filing_unjudged` with its filing, door, target and error) or `at_work` (a drop whose table a door
keeps acting on). While it stands, a trash release of its object answers 409 code 19.

**Diagnose.** The catalog's `events_relay_publish_failed` (the bus's answer) and `events_relay_keys_unavailable` (the
catalog cannot read `signing-public-<catalog identity>` from the secret store, so nothing owed is delivered until it
can) logs; `LakehouseTimerStopped` for the relay's timer. A refused row is logged as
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
`POST /management/v1/events-owed/{event_id}/retry` (`can_replay_parked_events`) or with Send again on the console's
Events page, and the next tick sends it; one nobody
will send is ended at `DELETE /management/v1/events-owed/{event_id}` or with Remove on that page.
`CatalogEventsOwedAging` is critical because an owed row is a change nobody has been told of. An `invalid`, `signature`, `identity`, `oversize` or `duplicate` refusal names its
cause; `duplicate` is an id the stream holds for another event within its window.

## Committed versions re-announced

**Symptom.** `CatalogCommitsReannounced` (warning): the catalog's `commit_reannounced` WARN logs name a table, a
version and an operation. `CatalogCommitsUnauthored` (critical): `commit_unauthored` ERROR logs name a table and
versions.

**Cause.** The commit is the outbox (LH-497). The catalog records the caller it authorized every commit for, a catalog
door's commit names its operation, and the catalog's reconcile timer (`catalog-commit-reconcile`) announces every version older than
`catalog.commitReconcile.graceSeconds` that the catalog's database holds no provenance row of (`rask.provenance`, written
in one transaction with the commit's row of events owed), on each table a door filed a commit for
(a row of `rask.commit_pending`); the walk (`catalog-commit-walk`, every `catalog.commitReconcile.walkPeriodSeconds`)
does the same over every claimed table, and is the one that finds a version committed past every door. A re-announced version is a write whose own
announcement the catalog holds no record of past the grace: lost between its commit and its row of events owed (a
catalog restart mid-write), or published with no row because the database refused the row (`CatalogLineageEmitFailing`
beside it), in which case the stream may hold the event twice under one id and a follower reads it once by that id. A
version whose row is still owed is the relay's (`CatalogEventsOwedAging`), and one whose row was refused waits at the
refused events door; the reconcile counts neither, since the catalog recorded both. An unauthored one is a version the catalog recorded no
author for at that version, whatever `rask.author` or transaction uuid it carries: a manifest finalized past every catalog
door, which only a credential that can write a final manifest can do, or an unkeyed insert whose author record
failed just after it landed (a `commit_author_unrecorded` ERROR log names that version, counted on
`catalog.commit_authors.unrecorded`). A version whose transaction cannot be read is counted the same way, and a
`commit_reconcile_unidentified` WARN log names it: no catalog commit leaves one.

**Diagnose.** For a re-announcement, look for a catalog restart or emit failures at the version's commit time; the commit
feed now serves the version, so a pipeline following it has caught up. For an unauthored version, look first for a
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
goes on with every other version and table. A door files its commit in the catalog's database before it makes it, so
while the database takes no filing a write door answers 503 code 17 and commits nothing.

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

**Symptom.** `CatalogDeclarationNotConverging` (warning) names the kind of step that has failed for ten minutes. The
catalog's `declaration_converge_failed` WARN logs carry the step with its object (`grant:<object>#<relation>`,
`revoke:<object>#<relation>`, `revoke_own_roles:<object>`, `revoke_declaring_role:<object>`, `release` or `read_grants`)
and the error. The step `read_declaration` is logged as a `declaration_unreadable` ERROR.

**Cause.** The catalog converges the estate's own grants the chart renders (its administrators, from
`auth.bootstrapAdmin`, and its services' roles on the root) on its `catalog-declaration-converge` timer (ADR 0235 §3).
One grant's failure leaves every other to the same tick, so the log names exactly what the estate does not hold as
declared. A tenant that is not as git declares it is read on its lakehouse resource instead: its `Ready` condition
names the catalog's refusal.

**Diagnose.** By the step:

- `read_declaration`: the mounted file is not a declaration (a person holding a
  machine role, a machine administering the estate, a role that is no machine role). Nothing is converged and nothing
  is released until it reads. Read it as the pod does:
  `kubectl get configmap <release>-catalog-declaration -o jsonpath='{.data.declaration\.json}'`.
- `read_grants`: OpenFGA or the catalog's database did not answer what stands and what an earlier tick wrote, so nothing
  is granted or revoked.
- `grant` or `revoke`: OpenFGA did not answer or refused the write, or the catalog's database did not record it.
- `revoke_own_roles` or `revoke_declaring_role`: the same, while taking a service's role on the estate from one of the
  release's own accounts, or the operator's role from any holder, that git does not name.
- `release`: the catalog's database did not answer the release of what the declaring identity marked.

**Act.** Correct the values and let the reconciler apply them; the next tick converges. A store or OpenFGA outage clears
on its own.

## A timer has stopped

**Symptom.** `LakehouseTimerStopped` (warning) names a timer (`catalog-events-relay`, `catalog-owed-steps`,
`catalog-idempotency-expiry`, `catalog-erasure-release`, `catalog-commit-reconcile`, `catalog-commit-walk`,
`catalog-branch-trash`, `catalog-manifest-reclaim`, or `catalog-declaration-converge`): the newest window any replica saw claimed began more than three of the timer's periods ago, or every turn
the timer took in fifteen minutes could not read or claim its window.

**Cause.** Each timer is a loop in every replica of its service. Once a window, each replica reads the timer's row of
`rask.timer_windows` in the catalog's database, takes the timer's session lock there on a login of its own, and claims
the window with one conditional upsert of the row; the replica holding the lock whose claim lands runs the tick, and
holds the lock until it ends (ADR 0230). A timer stops when no replica can read the row, take the lock or write the
claim, or when one replica's tick hangs: it holds the lock, every other replica's turn finds it held, and the row's
window stops moving. A read-only window holds every timer on purpose and does not page.

**Diagnose.** In the catalog's log (`kubectl logs deploy/rask-catalog -c catalog`):

- `timer_claim_unread` WARN, with the error: the catalog's database did not answer or refused the login (see the
  database's own alerts), or the catalog's role lacks its grant on `rask.timer_windows`.
- `timer_work_failed` ERROR, with a traceback: the tick itself raises. Its window stays claimed, so this does not page
  here; the tick's own alert does (the events owed, the reconcile, the reclaim, the converge).
- `timer_lock_lost` ERROR: the server ended the session holding a running tick's lock (an operator's terminate, a
  failover, the replica unreachable for about a minute), and the tick was cancelled; the next window runs it again.
- a `<service>-lock` session in `pg_stat_activity` held for longer than the timer's period while the alert fires: that
  replica's tick hangs. Its `timer_work_duration_seconds` has no sample since; restart that pod, which ends the login
  and with it the lock.
- no line at all: the loop is not running. A loop that ends ends its process (exit 70,
  [A process ended itself](#a-process-ended-itself-exit-70)), so look for restarts.

Read the row (`SELECT * FROM rask.timer_windows`): `window_start` is when the last claimed window began and `claimed_by`
the pod that claimed it; a replica whose tick runs now holds a session lock its login's `application_name` names
(`<service>-lock` in `pg_stat_activity`, with `pg_locks` showing the advisory lock). The same reading is in the
telemetry store without touching the database: `time() - max by (timer) (timer_last_claimed_seconds)` is the age of each timer's newest window, and
`sum by (timer, outcome) (increase(timer_turns_total[15m]))` says how each replica's turns ended. How long a tick
takes is `timer_work_duration_seconds` (a histogram by timer and outcome, recorded by the replica that ran the window):
`histogram_quantile(0.95, sum by (timer, le) (increase(timer_work_duration_seconds_bucket[6h])))` against
`timer_period_seconds` says how much of its period a tick uses as the estate grows.

**Act.** A database outage clears on its own: the first window after it is claimed and run, and every tick is
level-triggered, so nothing is lost but time. A lock ends with its login, so a replica that died holds nothing once the
server finds its client gone (about a minute, the login's TCP keepalives); a connection pooler in front of the database must hand the catalog session connections, since a transaction-mode pool
would drop the lock between statements.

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

## A table's owed name step is not settled

**Symptom.** `CatalogNameStepUnsettled` (warning) fires with the step (`create`, `register`, `rename`, `deregister`), and
the catalog's `name_step_not_settled` ERROR logs name the table's uuid and the error on every tick.

**Cause.** A door that changes a table's name owes the change on the table's row in `rask.governed_objects` before it
calls the backend, and the catalog's owed-steps tick settles one whose request stopped, on what `__manifest` shows once
the lease has passed (`catalog.api.name_steps`). It cannot settle a rename whose destination and source names other
tables took since (`name_step_rename_without_a_name`): no name is left to register the location under. Any other error
is the backend, the store or the catalog's database refusing the settlement.

**Act.** For the rename, free one of the two names through the catalog's doors (rename or drop the table that took it);
the next tick registers the location under it. For any other error, restore what the log names; the next tick settles
the step. Never clear `owed_step` on the row by hand: the row is what holds the location, and the step is what says
which name the bytes belong to.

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

`ErasureLateDerivedUnwatched` (warning): `erasure_late_derived_unread` ERROR logs name the class of the failure: a
malformed claim, the store unreachable, or the catalog's database not answering. Until it reads, no late derived
table is found; fix the claim, the store or the database and the next tick finds what it missed.

## An erasure's pins are not released

**Symptom.** `ErasureReleaseFailing` (warning): `erasure_release_failed` WARNING logs on the catalog name a release, its
table and the class of the failure on every tick, and its row in `rask.erasure_releases` holds that class in `last_error`.

**Cause.** The grace period is over and the tick cannot delete the tags or recreate the branches the release names: the
store refuses or does not answer, or objects stand at the location and open as no table. A release whose location holds
no object ends by itself (`erasure_release_bytes_gone`).

**Act.** Open the row's `location` with stock pylance to read the error the log leaves out, since its text can name the
person erased, and restore what it says. The next tick releases it. Never delete the row by hand: it is the only record
that the refs still keep the subject's bytes.

## Object store down → data plane

**Symptom.** Catalog reads/writes fail; Lance datasets unreadable. Every catalog pod goes `NotReady` while its read of
the control root fails (`dependency_unavailable` naming `dependency=store`).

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

**Symptom.** Authz fails across the estate, because this Postgres is OpenFGA's datastore.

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
ended without one, and as what. For the pool, the catalog's sessions: `SELECT pid, client_addr, usename, state, wait_event_type,
now() - xact_start FROM pg_stat_activity WHERE application_name = 'rask-catalog'` (the readiness read logs in as
`rask-catalog-health`). The rows pods log in under the same names, so `client_addr`, the pod's address, says whose a session is.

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
then raise `postgres.catalog.pool.size` (the catalog's pods) or `postgres.catalog.pool.rowsSize` (the rows pods), whichever
service's pool timed out, when the load is the cause.

## The rows pods do not answer

**Symptom.** `CatalogRowsPodsNotAnswering`. The doors that read or rewrite rows (create, insert, merge, update, delete, query,
count) answer 503 code 17 with `Retry-After: 5` (60 for a write lost under its `Idempotency-Key`), or 500 code 18 for a write
that may have landed, a create with `mode=Overwrite` among them. Every other door serves.

**Cause.** The catalog passes those doors on to `rask-catalog-rows` (ADR 0239), and no pod of it answers: each was ended for
memory, none becomes Ready, or the network policy `rask-catalog-rows` or the Service does not let the catalog's pods through.

**Diagnose.** `kubectl get pods -l app.kubernetes.io/component=catalog-rows`: `OOMKilled` as a container's last state is
memory. Otherwise `kubectl logs deploy/rask-catalog-rows -c catalog` and the pod's readiness name what it waits for, the
same dependencies as the catalog's. Pods that are Ready point at the network between the two.

**Act.** For memory, read `process_memory_usage_bytes` for `catalog-rows` and size it (OPERATORS.md § 1). For the rest, bring
back the dependency its readiness names.

## A subscriber retries without end

**Symptom.** `MaintenanceArrivalLaneRetrying` (`maintenance.arrivals.settled` at outcome `retried`): the maintenance
worker keeps asking for its write-event lane's deliveries again. Or `BusConsumerUnreachable` (`bus.pulls.failed`, by the
subject the alert names): the bus refuses every read of a subject a service follows, which is the catalog's control
topic, `catalog.control.v1`.

**Cause.** For the write-event lane, its handling answers *again* to every delivery, so the bus delivers each one after
the lane's delay instead of moving on. The lane reads each table's claim and puts its pass on the work queue, so a retry
this long means a step every message needs is failing, not one message. A message that never succeeds is ended on its
last delivery ([A delivery gave up](#a-delivery-gave-up)). For a followed subject, the stream the chart's stream Job
declares is not there, the bus does not grant the service the read, or the bus does not answer.

**Diagnose.** For the write-event lane, `nats consumer info LINEAGE maintenance-arrival` shows the deliveries awaiting an
acknowledgement (`num_ack_pending`) and what waits behind them (`num_pending`), and the worker's
`maintenance_arrival_retried` WARNING lines name the failing step and what it answered. For a followed subject, the
service's `bus_follow_failed` WARNING line carries the bus's answer, and the stream Job's last run
(`kubectl get jobs | grep nats-stream`, then `kubectl logs job/<release>-nats-stream-r<rev>`; a finished Job is removed
after an hour) whether the stream was declared. Then the dependency
named: [OpenFGA down](#openfga-down--503-everywhere), [Object store down](#object-store-down--data-plane).

**Act.** Restore the dependency, or run the stream Job again; the redeliveries or reads then succeed and the retries
stop. What was ended meanwhile is under [A delivery gave up](#a-delivery-gave-up).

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

**Symptom.** A catalog or maintenance container restarts with exit code 70 (`kubectl get pod` shows a restart,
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
`request_past_its_deadline_finished`, `_refused_its_commit`, `_failed` or `_cancelled` line for the same path; or `request_panicked` ERROR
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
object store, and a pod whose secret store is sealed cannot finish booting.

**Diagnose.** The alert's `service_name` names the service. Its log at ERROR shows the failing door and the problem+json
it answered (`status`, `code`). Then its readiness (`kubectl get pods`) and the dependency's section:
[OpenFGA down](#openfga-down--503-everywhere), [Object store down](#object-store-down--data-plane),
[The secret store sealed](#the-secret-store-sealed--no-app-starts).

**Act.** Restore the dependency.

## A tenant resource is not Ready

**Symptom.** `LakehouseResourcesNotReady` (warning) names a kind: at least one resource of it has stood with `Ready` not
true, for its current generation, for 15 minutes. Argo CD, where the platform loaded `deploy/argocd/lakehouse-health.yaml`,
shows the resource Degraded or Progressing.

**Diagnose.** `kubectl get lakehouseprojects,lakehousewarehouses,lakehouseroles,lakehousegrants -A` finds it, and
`kubectl describe` shows its conditions. The reason on `Ready` says what to do:

- `Refused`: a door refused the change; the message is the catalog's own problem type and detail.
- `Conflict`: another resource declares the id, git does not declare the object that stands (`adopt: true` takes it over),
  or the namespace may not declare the id. The `Conflict` condition says which.
- `CatalogUnreachable`: the catalog did not answer. `CatalogAnswered` is false on every resource then, the Ready ones
  among them, which keep what the catalog last answered.
- `Waiting`: something the resource names is missing or not Ready; the `Waiting` condition names it.
- `DependentsRemain`, `OperatorRoleMissing`: a deleted resource is kept, until the resources that name it are deleted, or
  until the operator holds its role on the estate again (docs/OPERATORS.md § 2).

**Act.** Correct the resource in git, or restore what did not answer. The operator tries a failed resource again within
its `recheckSeconds` (300 by default), so nothing needs a restart.

**What it does not say.** The count is the operator's own: with no operator running there is no series and the alert is
quiet. `kubectl get deploy rask-operator` answers that.

## Alerts by name

Each alert below is read from its rule in `deploy/alerting/rules.yml`; the rule's own description carries the detail.
Every log line named is in the service's container log (`kubectl logs deploy/rask-<service> -c <service>`; maintenance's
is `kubectl logs deploy/rask-maintenance-worker -c worker`).

**Events** (see also [Events owed not sent](#events-owed-not-sent)):

- `CatalogEventsSentWithoutRow` (warning): the catalog could not write the row that holds an announcement for its relay
  and published it once with none; one the bus did not take then is lost to the relay (a commit's waits for the commit
  reconcile, a control event's is gone). First check: the `event_not_owed` log, whose level says which (WARNING an
  outage of the database, ERROR a fault such as a refused grant on `rask.events_owed`).
- `CatalogEventsOwedAging` (critical), `CatalogEventsRefused` (warning): the catalog has owed an event to the bus for
  five minutes, a control event or a write's announcement, or holds events the bus refused. See
  [Events owed not sent](#events-owed-not-sent).
- `CatalogLineageEmitFailing` (warning): a write's announcement did not reach the bus when it was announced
  (`lance.catalog.reason`: `publish`, `unsigned`, `derive` or `unbuilt`; `lance.catalog.staged`: whether a row of events
  owed holds it for the relay). First check: the bus, then the catalog's `lineage_publish_failed` and
  `lineage_emit_withheld_unsigned` logs. `unbuilt` is the catalog's own fault, and its `lineage_emit_unbuilt` ERROR line
  says why. One no row holds is found by the commit reconcile, if the write's author was recorded.
- `ControlEventsLost` (critical): the catalog lost control events that nothing holds (it could not sign them, or the bus
  refused them and no row of events owed holds them). First check: the catalog's readiness (its signing key), the bus,
  and the `control_emit_withheld_unsigned` and `control_publish_failed` logs.
- `ControlEmitFailing` (warning): control emits have failed at the bus for 15 minutes and wait as rows of events owed.
  First check: the bus.
- `MaintenanceLineageEventsLost` (warning): a maintenance run report was written as no row of events owed and is lost,
  so the commit feed never serves it (`lance.maintenance.reason`: `unsigned` or `no_row`). First check: the worker's
  `maintenance_event_withheld_unsigned` or `maintenance_event_unowed` log, then the catalog's database. See
  [Maintenance run reports lost](#maintenance-run-reports-lost).
- `LakehouseTimerSlow` (warning): one run of a timer's work has averaged more than half the timer's period over an hour, for 30 minutes. First check: `timer_work_duration_seconds` by timer against `timer_period_seconds`, and the service's CPU; [A timer has stopped](#a-timer-has-stopped) names the series.
- `LakehouseTimerFailing` (warning): a timer's work has raised on every window a replica claimed, none returning, for 20 minutes. First check: the
  service's `timer_work_failed` log.
- `CatalogCommitAuthorsUnrecorded` (warning): the catalog could not record who committed a version. First check: the
  `commit_author_unrecorded` ERROR log (location, version, error), then the catalog's database (`rask.commit_authors`).
- `BusConsumerUnreachable` (critical): the bus refuses every read of a followed subject, so its follower takes nothing.
  First check: the chart's stream Job's last run (a stream it did not converge), then the bus.
- `BusPublishRefused` (warning): an event was built past the bus's claim-check size and refused unsent. First check: the
  publisher's `lineage_publish_failed` or `control_publish_failed` log.

- `CatalogNameStepUnsettled` (warning): the owed-steps tick has failed for 30 minutes on a change of a table's name a
  stopped request left owed. See [A table's owed name step is not settled](#a-tables-owed-name-step-is-not-settled).

**Timers** (see also [A timer has stopped](#a-timer-has-stopped)):

- `LakehouseTimerStopped` (warning): a timer of the catalog has claimed no window for three of its periods
  and no read-only window holds it, so its tick runs on no replica. First check: the service's `timer_claim_unread` WARN
  lines (the catalog's database, or the service's login at it), then `timer_work_failed` for a tick that raises.

**Tenants declared in git:**

- `LakehouseResourcesNotReady` (warning): resources of one kind (`rask_operator_kind`) have stood not Ready for 15
  minutes. See [A tenant resource is not Ready](#a-tenant-resource-is-not-ready).

**Catalog:**

- `CatalogDatabasePoolExhausted` (critical): the catalog's database pool has given requests no connection within its
  acquire timeout for 10 minutes, each answered 503. First check:
  [The catalog's database unavailable or its pool exhausted](#the-catalogs-database-unavailable-or-its-pool-exhausted).
- `CatalogRowsPodsNotAnswering` (critical): no catalog pod has had an answer from the rows pods for 5 minutes. See
  [The rows pods do not answer](#the-rows-pods-do-not-answer).
- `CatalogWritesShedSustained` (warning): bulk Arrow-IPC writes answered 429 for 15 minutes. First check: the catalog's
  write load; then add rows pods, or raise the limit it reached: `catalog.maxConcurrentWrites` for many small writes,
  `catalog.maxConcurrentWriteBytes` with `resources.catalogRows` for large ones (OPERATORS.md § 1).
- `CatalogListingLoadReachedInteractiveFrequency` (warning): namespace, table or warehouse listing above 1 request/s for
  30 minutes. Nothing is broken: re-read the per-route rates against ADR 0217's parked query store (decision 3).
- `CatalogEstateWarehouseFaulting` (warning): the catalog's estate-warehouse task has failed every try for 10 minutes
  on a fault no wait clears; `CatalogEstateWarehouseWaitingOnADependency` (warning): for 30 minutes on the object store
  not answering. The catalog keeps serving. First check: the boot task's WARN lines on the catalog (see
  [The estate warehouse's row is not made](#the-estate-warehouses-row-is-not-made)).
- `CommittedFilesUnrecorded` (warning): a one-call commit's added files could not be recorded in the catalog's database
  (`rask.committed_files`), so maintenance never checks them. First check: the `committed_files_unrecorded` ERROR line
  (location, version, error), then the catalog's database, or the object store where the error is the store's.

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
- `MaintenanceScanNotCompleting` (warning): no daily scan has completed in 26 hours, so no walk of the storage and no
  trash purge ran. First check: the same two counters for kind `scan`.
- `MaintenanceSchedulesNotQueued` (warning): for an hour the queue has not taken fired schedules, so those tables'
  passes, trash releases and orphan checks do not run; each is tried again after a delay. First check: the
  `maintenance_due_not_queued` WARNING line (subject, the bus's answer), then `nats stream info MAINTENANCE_TASKS` as
  the monitor user; a missing stream is the chart's stream Job to run again (re-sync the release).
- `MaintenanceStoreEventsEnded` (warning): the worker gave up on store events: `ended`, their handling was refused on
  every delivery; `unreadable`, the body is no S3 event record. Each one's table is passed at its daily recheck instead.
  First check: the `maintenance_store_event_ended` and `maintenance_store_event_unreadable` ERROR lines (subject,
  error); for `unreadable`, what the store publishes against the contract at `objectStore.events` in the chart's values.
- `MaintenanceBucketWithoutStoreEvents` (warning): a governed bucket sends no store events, so a committed file
  overwritten in place is found only at its table's daily recheck. First check: the
  `maintenance_bucket_without_store_events` WARNING line names the bucket; have it deliver every object write to
  `store.events` (`objectStore.events`).
- `MaintenanceBucketStoreEventsUnknown` (warning): the store refused or failed the read of a bucket's event
  configuration. First check: the `maintenance_bucket_store_events_unknown` WARNING line, then whether maintenance's
  store identity holds `s3:GetBucketNotification` on the bucket.
- `MaintenanceStoreEventsStuck` (warning): 900 or more store events await an acknowledgement, and at 1000 the bus
  delivers no more, so an overwritten file is found only at its table's daily recheck. First check: the
  `maintenance_store_event_retried` WARNING lines, which carry the error, and `maintenance_store_events_settled_total`
  by outcome (`retried` rising: the claim reads are refused).
- `MaintenanceTasksEnded` (warning): a task failed or outlived its worker on every one of its
  `maintenance.queue.maxDeliver` deliveries and was ended. First check: the `maintenance_task_ended` ERROR line (subject,
  last error); kind `unreadable` is a message no task parses.
- `MaintenancePassesOverran` (warning): a task has run past its bound (`maintenance.queue.maxPassSeconds` for a table's
  pass, `auditMaxSeconds` for the audit, `scanMaxSeconds` for the scan, half an hour for an orphan check); at twice that
  its replica exits and the task is delivered again. First check: the `maintenance_task_overran` ERROR line (subject, how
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
- `MaintenanceBaseFragmentsHoldingDeletedRows` (warning): a table on a data base holds rows a delete marked deleted, and
  their bytes stay, since no compaction can rewrite a fragment on its base
  ([ADR 0175](../adr/0175-a-data-base-is-its-tables-storage.md)). First check:
  `base_fragments_holding_deleted_rows` in the `maintenance_dataset_outcome` log, which names the table. The bytes go
  only with the table: its owner writes the live rows to a new one and drops this one, which matters where an erasure
  names it.
- `MaintenanceTableParked` (warning): maintenance of a table has been parked in the last day, so its
  versions are not reclaimed. First check: `lance_maintenance_refused_by` — `vend_denied` (403: no `can_maintain` on the table, or no
  such table) or `table_not_governed` (404: the catalog knows no such table); the `maintenance_vend_denied` and
  `maintenance_table_not_governed` WARNING lines name the dataset.
- `MaintenanceDriftRising` (warning): a drift category of the hourly audit's report grew in two hours, so something is
  producing it now; a gating category also blocks the trash purge. First check: the `reconcile_drift` log line for the
  category, which names the objects.

**Telemetry itself:**

- `TelemetryLost` (warning): a service lost spans or log records in the last quarter of an hour, and no store has them.
  First check, on its own counters: `error_type` on `otel_sdk_processor_*` (`queue_full`: it made more than the gateway
  took) and on `otel_sdk_exporter_*` (the gateway did not answer), and `http_response_status_code` on
  `otel_sdk_exporter_operation_duration_seconds_count` (the gateway refused: 401 is the service's token, 503 the gateway
  itself). Then the gateway. A pod killed before it handed over its last records counts nothing.

**The audit trail:**

- `AuditRecordsNotReachingTheTrail` (critical): the services emitted more audit records in an hour than the OTLP gateway
  admitted, and the missing ones are in no other store. First check: `audit_records_total` by `service_name`, then that
  service's `Failed to export logs` lines (its export queue filled or was refused) and whether the gateway's sender
  filter lists its ServiceAccount.
- `AuditAdmissionsUncounted` (warning): no `audit_records_admitted_total` series exists, so nothing compares the two
  counts and the alert above cannot fire. First check: that the gateway's audit pipeline counts what it admits
  (`docs/OPERATORS.md`, the OTLP gateway's prerequisites), and that `audit_records_total` exists at all.
