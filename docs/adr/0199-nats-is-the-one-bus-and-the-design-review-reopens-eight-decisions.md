# 0199. NATS is the one bus, the library takes subpackages, and the design review reopens eight decisions (2026-11-09)

**Track D closed 2026-11-15** by [ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md): the lakehouse runs no Dapr.

**Amended 2026-11-13** by [ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md): the open question whether projects, warehouses and grants become resources declared in git, and the direction for ADR 0192, are answered by the catalog converging what the chart declares (XC-213); the operator comes later and adds a status per object.

**Amended 2026-11-14** (XC-199 step D4, #787): every lakehouse service takes its deliveries on its own connection to the bus; see the amendment below.

**Decision 3 amended 2026-11-20** by [ADR 0224](0224-the-library-holds-what-two-services-share.md): the ten subpackages in a linear order are not built; a module one service alone imports lives in that service, the library imports no service, and grouping by job follows one concern per commit.

**Status:** accepted as a record of what is decided and what is reopened; no code has changed under it. Source: the owner,
2026-11-09, during a read-only audit of `packages/lakehouse` and `services/` against the `writing-python` and `fastapi`
references and of the architecture against the four facts: "ALSO adr WE HAVE CAN BE WRONG AND BE UPDATED FOR BEING MORE
CLOUD NATIVE, GITOPs, lance idiomatic, zero trust", "Nats only now is fine in my opinion", "fix all of them then! ADRs and
backlog", and, on the flat library, "Im not really a fan of this flat structure". The audit's findings, measurements and
ordered plan are the page "Lakehouse Code Audit" (https://claude.ai/artifact/QekgLUeWuYHdPPfggWqjCs); the package ids
below (P7, P11, D8, ...) are that plan's.

## Context

Measured 2026-11-09 on the working tree at `04e1a6e5f` (291 source modules, 77,330 lines), with the chart rendered under
`deploy/values-prod.yaml`:

- **An ADR was being read as a shield.** The audit first filed eleven gaps as accepted because a record existed for
  each. The owner's rule is that a recorded decision is judged by the four facts like any other design, and reopened
  when it loses.
- **The library is flat.** 67 modules sit at the top of `lakehouse/` beside five subpackages. `governed/` holds sign-in,
  authorization and secrets together in 6,016 lines.
- **The bus is already NATS in every respect.** The chart declares JetStream streams, durables, two work queues and a
  key-value bucket; all twelve Dapr Components in the render are `pubsub.jetstream`, a cron binding or the one secret
  store; and maintenance speaks to the bus through `nats-py` (ADR 0198 decision 5), because Dapr's subscription sends no
  in-progress ack and its publish no schedule header. A broker swapped by Dapr component would break maintenance and the
  stream Job whatever the component said.
- **The reference, read from source** (Lakekeeper `08b67d7`; its chart `040875a`; its operator `27fa1e1`). One core
  crate divides into `api/` (HTTP, and the one file that installs every layer), `server/` (the catalog operations) and
  `service/` (one directory per concern: `authn`, `authz`, `catalog_store`, `secrets`, `storage`, `events`, `tasks`,
  `health`, `idempotency`, `identifier`), with process composition in `serve.rs`. Every background service is named and
  supervised, and the process exits when one returns. Health is polled in the background per dependency. The same binary
  runs headless, with no HTTP API, as a worker, and refuses to start with no work. Its chart scales workers from zero
  with a KEDA ScaledJob reading a demand endpoint of the service. It builds its own CloudEvents and publishes them
  through a backend interface with a NATS and a Kafka implementation, at most once. It speaks to NATS and Vault with its
  own clients.

## Decision

Decided now:

1. **A recorded decision is judged by the four facts.** An audit or design reports "reopen ADR N" where a record loses to
   GitOps, cloud native, Lance-idiomatic or zero trust, naming the fact, and never lists a gap as accepted because it has
   a number. Reopening stays the owner's.
2. **NATS JetStream is the lakehouse's one bus.** "Swap the broker by configuration" is not a requirement. No second
   bus adapter is built; publishing goes through one small interface so a second sink stays possible. This retires the
   premise of [ADR 0195](0195-the-three-kits-fold-into-one-lakehouse-library.md) that events are "swapped by Dapr
   component".
3. **The library stays one package and takes subpackages named for the job each does**, as the reference's `service/`
   is laid out: `errors`, `secrets`, `authn`, `authz`, `storage`, `lance`, `catalog_store`, `events`, `serve`, `api`,
   lowest first, held by an import-linter `layers` contract. Measured against that layout, 17 of 103 cross-package
   imports point up; they are cut before the move (P7). This amends ADR 0195's "organised by module"; its one package,
   no extras and no audience contracts stand.

Reopened, each decided in the package that implements it and not before:

| Record | Loses to | Direction | Decided with | Confidence |
| --- | --- | --- | --- | --- |
| [0027](0027-control-events-broadcast-ring-buffer.md), [0028](0028-control-events-per-replica-cursor-boundary.md) | cloud native: a cursor and buffer per replica; a cursor read on another replica answers an empty page (`docs/chart/templates/services.yaml.md`) | the poll reads the durable stream by sequence | P12 | high |
| [0153](0153-the-app-chart-is-the-product.md) | nothing: the record is right and the production render contradicts it (a one-replica Collector with host-path mounts) | the render is brought to the record | P14 | high |
| LH-538 (no record) | Lance-idiomatic: `lance.compaction.*` is refused where `lance_docs/lance/format/table/table_config.md:10-12` expects an implementation to honour `lance.` keys | a record of its own stating the reason, or the refusal dropped | P6 | high |
| [0188](0188-a-lost-publication-is-announced-from-its-tag-and-lifecycle-markers-stay-best-effort.md) | cloud native: a table's declare, register, rename and drop markers are at most once, so a consumer that acts on them can miss one | the markers ride the outbox the commit announcements ride | P13, after the store requests per door are counted | medium-high |
| [0185](0185-the-catalog-reclaims-each-roots-namespace-index-and-holds-no-connection-past-it.md) | cloud native: the reclaim, and four other reconcilers, run in the serving process on every replica | a headless catalog worker role, one owner per tick | settled 2026-11-23 (ADR 0185): one owner per window is in, a tick was timed at 1,000 tables and its cost cut, and no worker role is built | medium-high |
| Ruling of 2026-08-28 (`chart/values.yaml`, autoscaling on CPU, KEDA declined) | cloud native: a replica's throughput is bounded by 40 worker threads, which CPU does not show | scale on requests in flight and on queue depth | P14, after a load test at 1, 2 and 4 replicas | medium |
| [0192](0192-a-services-roles-are-granted-at-the-catalogs-doors-scoped-to-the-tenants-it-serves.md) | GitOps: a client's grants exist only in OpenFGA, so an install from git does not recreate them | grants declared in git and converged by the planned operator, the doors kept for people | the operator's own design; 0192 stands until then | medium |
| [0198](0198-maintenance-is-driven-by-commits-and-a-clone-keeps-its-source-by-a-tag.md) decision 5, [0166](0166-a-secret-read-from-the-store-is-re-read-on-a-ttl.md) | cloud native and zero trust: two bus clients and two credential paths in one product; a bus seed and a shared app token that never expire | follows the move off Dapr: one direct path, each pod trading its ServiceAccount token for short-lived credentials | D8 | follows D |

Kept after the same judgement: [ADR 0102](0102-the-sweep-is-the-one-reclaimer-lance-s-commit-path-auto.md)
and 0103 (one reclaimer, which `lance_docs/lance/guide/read_and_write.md:1140-1152` supports), ADR 0162 (the lakehouse
builds nothing), ADR 0157 and 0164 (stock clients commit through `version/create`, the directory catalog's own
put-if-not-exists finalize), ADR 0170 and 0197 (a workload's store identity is its ServiceAccount token), and
[ADR 0186](0186-a-commit-that-lost-its-race-takes-its-refs-turn.md): replanning in place of Lance's rebase is not
Lance-idiomatic (`lance_docs/lance/format/table/transaction.md:843-848`), and it stays until pylance's `update` and
merge take transaction properties.

## Consequences

- **Moving off Dapr is the plan's track D**, its own row after LH-494 (#638) closes, with an ADR of its own at D8. With
  NATS as the one bus, what Dapr still gives the lakehouse is credential custody: the bus seed and the store login stay
  out of the app container. Its replacement is unproven on the estate's versions (a store login from the pod's projected
  token, NATS auth callout), which is D0's work. The CloudEvent envelope is added by the sidecar today
  (`lakehouse.control_events`), with no `type` or `subject` of the lakehouse's own, so the lakehouse builds its envelope
  first (D1), whether or not the rest follows.
- **The reference's process shape is adopted as packages of the plan, not as records**: a background loop that ends
  ends the process, health polled in the background per dependency, a body cap with a request timeout and a panic
  catcher installed by the app factory (P2), and a worker role of the same image (P11).
- **A row that implements a reopened record amends that record in its own commit**, with the measurement that settled
  it. Until then the record describes the code as it runs, and its header says it is reopened here.
- **The audit's second pass, the same day, reopens one more record and admits three rows.** Twelve further reviews
  (the catalog's authorization layer, the auth plane and model, maintenance and lineage, the spec's 54 operations and
  the rest of `lance_docs`, telemetry, delivery, the docs, the console, the live suites) are on the same page.
  [ADR 0083](0083-a-service-is-the-serviceaccount-its-projected-token-names.md) loses to zero trust ("every credential
  scoped and short-lived"): its accepted 660 s is the kubelet's projection, not a bound a door enforces
  (`lakehouse/governed/machine_identity.py`); the direction is a local ceiling on `exp - iat`, decided with the
  authorization-model package (P17), confidence high. The second pass's HIGH findings are rows LH-575 (#797), LH-576
  (#798) and XC-202 (#799), and additions to #793, #794, #796, #788 and #144. Proposed by a reviewer and not judged
  here: ADR 0038, 0033, 0116 and 0061.
- **The operator's scope, read from the reference operators' source on 2026-11-10**
  (`docs/architecture/operator-findings.md`), reopens one more record. [ADR 0196](0196-an-install-from-git-converges-under-argo-cd.md)'s
  last consequence loses to zero trust: an operator that continuously reconciled production store policies, bus
  permissions and signing pairs would hold the platform store's admin credential, the bus account's signing key and
  write access to the secret store. Direction: the operator reconciles projects, warehouses and grants through the
  catalog's doors and replaces no provisioning Job; decided with the operator's own design, confidence medium-high.
  Decided by the owner on 2026-11-10 ("Go for operator"): it is written in Go on kubebuilder, its own release.
- **The bus credential of track D is settled from sources and measured on 2026-11-10**
  (`docs/architecture/bus-credentials-findings.md`; the owner: NATS is run secured and hardened by the platform team).
  Each pod sends only its projected ServiceAccount token, over TLS; the platform's auth callout verifies it and returns a
  user signed by that service's scoped account signing key, expiring in minutes, and the server enforces the key's scope.
  The pod holds no bus credential at rest (`default_sentinel`). Measured on nats-server 2.15.2 with nats-py 2.16.0: an
  expiry closes the client for good, so the client refreshes before expiry and rebuilds in-process on close, with no
  message lost across expiries, token rotation and a callout outage. mTLS mapped to users cannot work in operator mode.
  Until the callout runs, a credential read from the store into memory is the interim, and it is not short-lived.
- **Two things waited on the owner and were in no package**: a public, per-project CloudEvents stream for clients
  (decided 2026-12-07, [ADR 0233](0233-the-commit-feed-is-the-integration-contract-and-the-bus-stays-internal.md): the
  commit feed is the contract and no stream is built), and whether projects, warehouses and grants become resources
  declared in git (decided, [ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)).

## Amendment (2026-11-14): the services take their deliveries on their own connections

Source: #787 (XC-199), step D4 of track D, which the owner started with `/implement #787`. No event reaches a lakehouse
service through a sidecar any more: lineage and the maintenance worker pull durable consumers the chart's stream Job
declares, each catalog replica follows CATALOG_CONTROL by reading it by sequence, and each service does so on the
connection it already published on (`lakehouse.bus`; the worker's queue connection, ADR 0198 decision 5). So the two bus
paths this record reopened ADR 0198's decision 5 for are one, and the render's Dapr objects are the secret store
Component, the cron bindings and the Configurations: no `pubsub.jetstream` Component and no Resiliency remain, and the
catalog's and lineage's sidecars stay only for their cron ticks until the track's later steps. The reason is the
sidecar's subscription, which could not be rebound after a configuration change, closed for good after a bus outage of
about two minutes, set no header, sent no in-progress acknowledgement, and rolled pods on every edit. The reopening of
ADR 0027 and 0028 is not answered by this: each replica still keeps its own buffer and cursor.
