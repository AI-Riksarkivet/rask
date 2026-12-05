# Resilience & failure modes

What happens when a service goes down, can we get corrupted state, and how do we recover.

> **The standing chaos suite.** Criterion 5's drills (`tests/e2e-py/test_the_estate_is_resilient.py`, [[XC-095]]) take
> one dependency down at a time (the object store, OpenFGA, the bus, the issuer, the secret store) or kill the
> catalog mid-commit, drive the doors a pipeline uses while it is gone, restore it, and hold the estate to criteria 1
> and 4: every version a commit the pipeline made, and the catalog owing the bus nothing. The e2e-stack kind lane runs them on every push, last, with `--chaos`; the deployed release runs
> them only when invoked explicitly (`bash scripts/e2e_live.sh -m phase1 --require-live --chaos`), and a plain live
> drive selects none. Their measured record is the next section; the table after it is the earlier point-in-time
> record, each row run once by hand.

## The core guarantee: at-least-once + idempotent → no corruption, no loss (within bounds)

The event-driven path is `catalog --publish on its own connection--> JetStream (LINEAGE / CATALOG_CONTROL streams) --> consumer --pulled or followed on the service's own connection--> service`.
Two properties make it safe:

1. **Durable buffer.** Both streams use **Limits retention** (messages persist after ack, up to `max-age`
   168h), so an event survives the subscriber being down.
2. **An idempotent record.** The catalog writes a commit's provenance (`rask.provenance` and its links, ADR 0231) in the
   transaction that owes the commit's event, and every statement is idempotent, so a re-announcement lands no second
   row. A follower of the commit feed identifies an event by its id: the stream stores a resend inside its two-minute
   duplicate window once, and holds an event twice under one id when a resend falls outside it. The worst failure mode
   is *under-reporting* (a lost event), never a corrupt one.

## Criterion 5's drills, as measured

Each drill ends with the readings criteria 1 and 4 hold the scenario to. Every version is a commit the pipeline made,
carrying the run it named, and the catalog owes the bus nothing once the dependency is back. The durations are each drill's
whole run, outage and recovery included, on the e2e-stack kind lane (run 39049821010).

| Dependency | Taken down | What the doors answer while it is gone | Kind lane, 2026-10-17 |
| --- | --- | --- | --- |
| Object store (`rask-rustfs`)¹ | scaled to zero | A write through the catalog's insert door is refused 503 code 17, or gets no answer within the bound the catalog's own store timeouts set (2 × 6 listings × (retries + 1) × max(connect, request): 60 s at the defaults). It never lands while the store is gone. | 24 s |
| OpenFGA | scaled to zero | A governed write answers 503 code 17 at its authorization check: never an allow, and never a deny that would read as a missing grant. | 20 s |
| The bus (`rask-nats`, three nodes) | scaled 3 → 0 for 150 s | Commits and grants land, and their announcements wait as rows the catalog owes the bus, which its relay sends once the bus is back (measured on the outboxes the rows replaced; the row path is not yet drilled on this lane). Each service's own connection is opened again by its own loop (`lakehouse.events.bus`), and its consumers are pulled or followed again on it (below). | 320 s, 150 s of it the outage² |
| Dex | its Service cut from its pod | A door holding the issuer's key set (300 s) accepts an existing token. A door that must fetch the key set answers 503 code 17, never 401, and accepts the token again once Dex is back, with no restart. | 69 s |
| The secret store (`rask-openbao`) | sealed in place | The catalog goes on signing with the key it holds for as long as the login the store last admitted it under stands (`openbao.identity.tokenTtl`, 15m by default; ADR 0203), so a write it can still announce lands. Once that login has run out it drops the key at its next re-read (300 s), then refuses every write it would announce with 503 code 17 before committing it. The store's contents survive the seal, so nothing is minted again. | 5 to 6 min on a 2-minute login (a kind lane of my own, 2026-11-22) |
| The catalog | its uvicorn SIGKILLed, four writers committing through `version/create` | Every acknowledged commit lands once, a commit whose answer the kill lost lands at most once, and no run lands twice: Lance's put-if-not-exists of each `_versions/` manifest keeps one history. | 168 s |

¹ Measured on the RustFS fixture (ADR 0168): run 39129931426, main's e2e-stack lane, 2026-10-18; the drill passed
again on the estate rebuilt on RustFS from empty the same day (helm rev 1, "XC-163 from empty 9858db38").

² Measured 2026-10-17 on the sidecar delivery path. The drill has not been run on the pull consumers (XC-199 step D4,
2026-11-14).

**A bus outage of any length leaves every service pulling again once the bus is back, with no pod restarted.** Each
service publishes and takes its deliveries on a connection of its own (`lakehouse.events.bus`). While that connection is away
a publish fails at once: the catalog's event stays a row it owes the bus, which its relay sends once the bus is back,
and a maintenance run report is lost and counted (`MaintenanceLineageEventsLost`). nats-py reconnects by itself through a
short cut; past its attempts, or when the bus ends the session, the service's own loop (`Bus.keep_connected`) opens a
new client with the credential the secret store holds then. The catalog's control topic (`Bus.follow`) is followed again
from the message after the last one it handed on. The connection loop is measured
against a three-node bus on the nats-auth lane (`tests/e2e-py/test_nats_admits_each_client_only_to_its_own_subjects.py`).

The maintenance worker holds its work queue on a connection of its own (`maintenance.services.queue.TaskQueue`), which
reconnects for ever. A bus that refuses its credential or ends its session ends the replica, and Kubernetes starts it
again with the credential the store holds then.

## Chaos experiments (all recovered with zero loss)

| Experiment | What happened | Result |
| ---------- | ------------- | ------ |
| **Poison-inject 2026-09-14: a NON-CloudEvent body** (`rawPayload`) | the sidecar could not deserialize the envelope, dead-lettered it in **21ms with ZERO retries** (ahead of any retry policy), and the dead letter reached the DLQ topic as the same unreadable bytes | **parked INVISIBLY** — `/dlq-event` never ran, so no ERROR log and nothing for a dead-lettering alert to fire on. Tracked as LH-151 |

Since 2026-11-14 (XC-199 step D4) no sidecar stands between the bus and a reader, so a body that is no event envelope
reaches the reader's own handling: the commit feed passes it over and counts it `unparseable` on
`catalog.commit_feed.events`.

So: **a service going down delays the pipeline; it does not lose or corrupt data.** A transient dependency failure is
asked for again by the lane that met it, on the numbers that lane names:

- **The maintenance worker** hands an announcement it cannot settle back with a delay drawn at random up to a bound
  that doubles with each delivery, and ends it on its `maintenance.queue.maxDeliver`-th (10): the table's recheck
  backs it up.
- **The catalog's control lane** judges an event whose signature keys it cannot read 5 times, 15 s apart, then gives it
  up (`bus.deliveries` outcome `failed`): the event is a refresh hint, and the audit trail is the record. It waits that
  way at most once in five minutes: a replica is handed one event at a time, so a wait holds back every event behind
  it, and until the five minutes have passed an event whose keys cannot be read is given up on its one judgement.

> **Delivery semantics per consumer.** The stream Job declares every durable consumer (`lance.busConsumers` in
> `chart/templates/_helpers.tpl`), and a service that pulls binds to its own and creates none. The worker's replicas
> share `LINEAGE/maintenance-arrival`, so each event is delivered to one of them, from the events published after the
> consumer's creation (`new`), so an event published while every worker was down is delivered on recovery. Each catalog
> replica follows `CATALOG_CONTROL` by reading it by sequence, so every replica sees every event, in the stream's order.
> A follower of the commit feed reads `LINEAGE` by sequence through the catalog's door, from a cursor it keeps itself.

## Where it CAN bite — the real gaps (honest)

1. **The commit-to-row window.** The catalog announces a write *after* the Lance write commits to S3
   (`catalog.services.owed_lineage`): the announcement is a row the catalog owes the bus (ADR 0230 §7), written
   signed in a transaction of its own right after the commit, published by the door and marked sent, and a publish the
   bus did not take is sent by the catalog's relay of events owed. A Lance commit is the object store's, so it cannot
   share that row's transaction: a crash **between the S3 write and the row** loses the announcement while the data
   exists on storage. The commit reconcile closes that window ([[LH-497]], "the commit is the outbox"): it reads each
   table's version log and announces every committed version the catalog's provenance rows lack, under the event id the
   row would have held. With the database not answering after the commit, the announcement is published once with no
   row behind it; if the bus does not take it either, it waits for the reconcile. Maintenance publishes each run report
   (`expire_versions`, COMPLETE or FAIL) once (owner, 2026-12-03): a report the bus does not take is lost, counted and
   alerted (`MaintenanceLineageEventsLost`), and the run itself stays recorded on `lance.audit`. Nothing inside the
   lakehouse reads those reports, so no copy is kept to resend. What the catalog owes is measured by its relay
   (`catalog.events_owed.owed`, `.oldest_age`) and refused rows are listed at `GET /management/v1/events-owed/refused`.

2. **Durable cursors.** The worker's consumer is durable ([[LH-303]]): it keeps its place across pod death and
   redeploys, so an event published while every worker is down is **delivered on recovery** instead of skipped. A
   follower of the commit feed keeps its own cursor, any catalog replica answers it, and it is told `reset` only when it
   fell behind past the stream's retention (`nats.streamMaxAgeSeconds`). The catalog's control topic needs no durable consumer: each replica reads the stream by
   sequence, begins after the stream's last message when it first connects, and asks for the message after the last it
   handed on, through a read the bus refused and a connection it lost ([[LH-305]]). A stream removed and made again
   numbers its messages from 1: a replica that finds the topic's last message behind its place begins at the new
   stream's first and logs `bus_follow_began_again`.

3. **Single points of failure (single-node infra).** Every stateful backing store runs as **one replica** on
   kind — this is a **demo topology, not an HA one**. If any of these pods dies, the pipeline stalls until it
   restarts (no data loss — PVCs persist — but no availability either):
   - **Postgres** — OpenFGA's datastore: the `postgres` fixture's one StatefulSet pod in development, the
     platform's in production. Down →
     authz checks fail, and every governed door answers 503 code 17.
   - **NATS / JetStream** — three nodes, `streamReplicas=3`, each on its own volume; the one bus every event rides. All
     down → no event flows: the catalog's writes still land and their announcements wait as rows it owes the bus, which
     its relay delivers once the bus is back; a maintenance run report published meanwhile is lost and counted.
   - **The object store** (the RustFS fixture in development) — the S3 data plane. Down → no Lance read/write.
   - **The secret store / OpenFGA / Dex** — one pod each in development (the store and Dex are fixtures; production
     names the platform's). The store sealed or unreachable: a signer goes on signing with the key it holds until the
     login the store last admitted it under has run out (`openbao.identity.tokenTtl`, 15m by default), drops the key at
     its next re-read (300 s), and from then the catalog refuses every write it would announce; the bus is dialled with the pod's own token, not a credential read from the store. OpenFGA down: every governed door answers 503 code 17. Dex down: a door that still holds
     its key set accepts the tokens it verifies for up to 300 s, and one that must fetch the key set answers 503 code 17.
   *Fix (prod):* multi-replica + `streamReplicas=3` for NATS, the platform's Postgres HA behind OpenFGA, a replicated
   object store. Tracked as infra work; **the app tier is already `replicas`-ready** (stateless, PDBs shipped).

4. **Lineage lifecycle emits.** **deregister** emits a lineage marker. **rename** emits one `RENAME` dataset change on
   the new name, naming the old one as `previousIdentifier` and the table's uuid, so a follower of the commit feed follows
   the table across it
   (ADR 0173 §10, ADR 0191).

5. **A consumer's config converges on every reconcile, and a change the bus refuses fails the reconcile.** The services
   bind to the consumers the chart declares and create none, so no consumer exists under a config the chart does not
   describe. The stream Job's declare phase edits every declared consumer to its rendered config in place, as it does
   every stream. Measured on natscli 0.5.1 against nats-server 2.15.2, 2026-11-14: a changed `ack_wait`,
   `max_ack_pending`, filter or metadata is applied in place, an unchanged config edits to no change, and a changed
   start sequence or `max_waiting` is refused (`... can not be updated (10012)`). A refused edit fails the Job with the
   server's reason, and the services keep pulling the consumer as it stands. The retire phase, after the sync, removes
   each consumer the chart no longer declares that carries the release's mark (`rask.dev/release`); a consumer with no
   mark is another subscriber's and is never touched. Each phase's log is its Job's
   (`kubectl logs job/<release>-nats-stream-r<rev>`, `kubectl logs job/<release>-nats-stream-retire-r<rev>`).

## Operational hardening (k8s posture)

Cloud-native guards on the *deployment*, complementing the event-path guarantees above. All applied via the
chart and live-verified on kind.

- **No plaintext secrets in the render.** OpenFGA's datastore DSN comes from `secretKeyRef`
  (`datastore.existingSecret`), not a hardcoded `postgres://lance:lance@…`; the S3 secrets are
  consumed from OpenBao at boot when a secret store is configured. `helm template -f values-prod.yaml` shows
  zero plaintext secret values in env/args.
- **Graceful rollout drain.** Every app Deployment has a `preStop` sleep + `terminationGracePeriodSeconds`
  (maintenance gets a longer budget, so a running table pass finishes inside `maintenance.queue.drainSeconds`) so endpoint removal propagates before SIGTERM —
  in-flight requests drain instead of connection-refusing (`lance.preStop`, `lifecycle.*`).
- **Bounded publishes.** Every `lakehouse.events.bus.publish_event` runs under its caller's `timeout_seconds`, and a publish
  with no connection fails at once, so a bus that does not answer cannot hold a write handler.
- **Liveness + readiness probes on every workload.** App pods get an HTTP `readinessProbe` (`/readyz`,
  dependency-aware) **and** `livenessProbe` (`/livez`, process-up only — never restarts on a slow backend);
  a workload with no HTTP health route gets a `tcpSocket` probe (`lance.appProbes` / `lance.tcpProbes`).
  `/readyz` answers from memory: each dependency is read in the background every 5 s (`lakehouse.process.health`);
  the catalog's store and OpenFGA gate, and the bus, the secret store and maintenance's object store are reported
  only (ADR 0203).
- **A background loop that ends ends its process.** Every loop a lakehouse process starts runs under
  `lakehouse.process.supervision.Supervisor`; one that ends while the process serves ends it (exit 70) so Kubernetes
  starts the container again, rather than leaving a Ready pod that does nothing (ADR 0203).
- **Every request has a deadline and a panic catcher.** A request with no answer begun after
  `requestDeadlineSeconds` (300 s) is answered 503 code 17 and its door runs on to its commit or its undo; a native
  panic inside one is a 500 problem body, and the process serves on (ADR 0203).
- **Restricted container securityContext on every app pod.** `runAsNonRoot` (images ship a numeric
  `USER` — uid 10001 — so the kubelet can verify non-root at admission), drop **ALL**
  capabilities, no privilege escalation, `seccompProfile: RuntimeDefault`, and `readOnlyRootFilesystem`
  with a writable `/tmp` emptyDir for scratch (`lance.securityContext`, `security.readOnlyRootFilesystem`).
- **A timer's tick runs once a window.** Every replica of the catalog runs each of its fixed timers'
  loops; the timer's session lock on the catalog's database lets one replica run its tick at a time, and one conditional
  upsert of the timer's row (`rask.timer_windows`, `catalog.services.timer_windows`) lets one claim each window. A window
  is named by when it began on the database's clock, so no two pods' clocks are compared. A lock ends with its
  login: a replica that dies holds nothing once the server finds its client gone (about a minute), and a replica whose
  lock the server ended cancels its running tick, so two replicas do not work at once. A timer whose claims stop moving
  pages (`LakehouseTimerStopped`).
## Invariants of the lakehouse's own background work

The lakehouse runs no batch pipeline ([ADR 0155](adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)); a
pipeline's own invariants are its engine's business. One rule binds the work the lakehouse does run:

- **A stopping worker starts no task it would cut.** A task a pull answers as the maintenance worker stops is handed
  back to the bus undelayed (`maintenance.services.queue_worker.Worker._hand_on`), so another replica runs its pass
  rather than one that would end under the drain, and the hand-back spends no delivery the task needs.

## Prod hardening backlog (delegate-to-platform — NOT dev-blocking)

The 2026-07-05 don't-reinvent audit confirmed we **reinvent nothing Kubernetes owns** (zero code to delete), but
several **native switches are off** — deliberately deferred because they are prod-only (kind's default CNI
ignores NetworkPolicy) and footgun-sequenced. Full list + fix order in [`docs/adr/0009-12-prod-hardening-backlog-native-switches-off.md`](adr/0009-12-prod-hardening-backlog-native-switches-off.md) §12:
the big one is **L3 network** (no default-deny; the OpenBao secret store is reachable by any pod today),
then **least-privilege ServiceAccounts** (~13 pods on `default` with a mountable API token), **infra-pod
securityContext** (app tier hardened, infra not), and **Pod Security Admission** enforcement. Do not rush
these into the dev baseline — default-deny egress without a kube-dns allow bricks the cluster, and restricted
PSA would reject `openfga-migrate` until its root init container is hardened.

## Bottom line

- **Corruption:** not possible on the event path — the catalog's provenance writes are idempotent, and a follower keys
  each event on its id.
- **Loss:** only in the commit-to-row window (a crash between the write and its row, or a row the database refuses
  AND a publish that fails), which the commit reconcile closes from the version log; and a maintenance run report the
  bus does not take, which is counted and pages while the run itself stays on `lance.audit`. Everything owed or
  successfully published is durable and replayed.
- **Recovery:** automatic — a delivery asked for again for transient faults, and JetStream buffer + replay for downed
  services.
- **Hardening roadmap (for prod):** durable pull consumers the chart declares + each lane's retry and end (shipped)
  · the catalog's events owed as rows of its database (shipped, ADR 0230 §7) · maintenance's run reports sent once and
  a lost one counted (#881).
