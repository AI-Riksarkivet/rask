# Durability & deployment tiers

This makes explicit what the chart only *implied*: which parts of the system are **ephemeral compute**,
which are the **durable data** that must be backed up, and which should be **external / managed in
production**. The product chart runs rask's own services; the object store, the secret store, Dex, NATS, the
Postgres behind OpenFGA and the observability store are prerequisites (ADR 0153), installed in development from `deploy/fixtures`.

## The three tiers

### 1. Ephemeral compute — stateless, roll freely
The FastAPI services and the event plumbing hold no durable state; they can be killed, scaled, or
re-imaged at any time with no data loss.

- `catalog`, `maintenance` and the console's static-file server
- Dex (a prerequisite)

These read their config from env / OpenBao and their data from the durable tier below. Rolling them is a
no-op for data.

### 2. Durable data — must persist + be backed up
| Store | Holds | Persistence | Lifecycle |
|-------|-------|-------------|-----------|
| **Object store (S3)** | the **lakehouse** (Lance datasets), trash and the registries | the RustFS fixture's PVC in development; the platform's S3 in production | the permanent data asset — lives for months/years |
| **Postgres** | OpenFGA's authz store, and the catalog's database: its governance records and the provenance of every announced commit (ADR 0230, ADR 0231) | the platform's Postgres; in development the `postgres` fixture's PVC, with no backup | grows with history; permanent |
| **NATS JetStream** | the commit topic's stream (the commit feed a follower reads at the catalog) and the control and maintenance streams | PVC (`fileStore`) | transient (replay window); survives restart so no event is lost across a roll |
| **Secret store** | secrets | none in the chart ([[XC-149]]): the platform's Vault or OpenBao in production (tier 3); the dev OpenBao fixture is in memory and its seed writes it again | permanent, the platform's |

#### Object-store commit safety (conditional writes / CAS) — VALIDATED ✅

Lance's correctness under concurrent writers rests entirely on the object store honoring **put-if-not-exists**
(`If-None-Match: *`): every commit publishes `_versions/N.manifest` conditionally, and the format requires the
store to guarantee **exactly one writer wins** that race (`lance_docs/lance/format/table/transaction.md:15-22` § Storage Primitives). A
store that silently *ignores* the header accepts both PUTs and silently loses a commit — a real failure mode
(GCS S3-interop) that a single-writer smoke test never catches, so a store has to be proven, not assumed.

**RustFS enforces CAS: measured 2026-07-05 with the harness below, and again 2026-10-18 on RustFS 1.0.1** (16 writers
racing `If-None-Match: *` on one key, one winner in each of 20 rounds; `If-Match` with a stale ETag answers 412;
`scripts/rustfs_sts_measure.py`, the audit in git history at 64ef118a9, [ADR 0168](adr/0168-the-development-object-store-is-rustfs.md)). The `tests/e2e-py/test_object_store_cas_e2e.py` harness (`make
e2e-cas`) validates it in three tiers against the deployed store, asserting **data invariants** (not S3 error
names): (1) a second `If-None-Match: *` PUT of a live key is rejected **412** and does not overwrite; (2) 8
threads racing the same key at a barrier yield **exactly one winner per round** (the silent-ignore detector);
(3) 8 processes each appending 100 rows to one Lance dataset **all land — 800/800 rows** with the full id set
intact, exercising Lance's real manifest-CAS commit+retry path under contention. All three pass. This is the
gate for any backend swap: re-run `make e2e-cas` against a candidate store before trusting it with the
lakehouse. If a store FAILS, the remedy lance_docs describe is an external manifest store: the namespace's
`managed_versioning`. The catalog serves it (ADR 0157, LH-471 #597: stock clients commit through `version/create`),
but it finalizes each version through the `dir` backend's own put-if-not-exists on the same store, so it is no remedy
for a store that ignores the header.

### 3. External / managed in production
Development runs every store in-cluster; production names the platform's — disable the in-cluster copy and point
the apps at the external endpoint:

| Service | Why external in prod | How (wired) |
|---------|----------------------|-----|
| **S3 lakehouse** | the permanent system of record; you want a managed, replicated, lifecycle-policied object store (AWS S3 / a multi-node RustFS or Ceph cluster) | `objectStore.enabled=false` + `objectStore.externalEndpoint=…` → catalog/maintenance + vending connect there |
| **Postgres** | a managed DB for backups, HA, PITR | the chart runs none. With the platform's OpenFGA (`openfga.enabled=false`) it names none; with the chart's OpenFGA, `postgres.enabled=false` + `postgres.externalHost=…` (+ `postgres.user`/`postgres.database`) → OpenFGA's config file names it |
| **OpenBao / secrets — app tier** | a hardened external Vault / cloud KMS | `openbao.enabled=false` + `openbao.externalAddr=…` → each service logs in to the external Vault itself, as its own ServiceAccount, and reads its secrets there (`RASK_SECRET_STORE_ADDR`, `lakehouse.governed.secrets`), and there is **no** plaintext-env fallback; the chart renders no store in any mode, and `openbao.egress` admits only the store's readers to it |
| **infra-tier Secret** | the `infra-credentials` Secret (OpenFGA's config file, carrying the Postgres password OpenFGA and its migrate Job read; rendered only while the chart runs OpenFGA) and, on the dev store, `object-store-root` must come from the secret store, never from chart values | always synced from the store by the External Secrets Operator, a prerequisite (the render refuses a cluster without `external-secrets.io/v1`): `<release>-infra-credentials` from the store's `postgres` key (with `openfga.enabled`), with the OpenFGA DSN assembled from the fetched password; `<release>-object-store-root` with `objectStore.enabled` (`chart/templates/external-secrets.yaml`) |
| **Observability** (each service → the platform's OTLP gateway → its store) | you don't want observability to die with the cluster it observes — run the store on a separate platform/cluster | the product chart renders no Collector (ADR 0215): with `observability.enabled` each lakehouse service exports OTLP/HTTP to **`observability.export.endpoint`**, the platform's gateway, presenting its pod's ServiceAccount token for `observability.identity.audience`. Tailing logs, scraping OpenFGA, routing the `lance.audit` scope to its own table and the store, dashboards and alerting are the platform's (ADR 0153; development: the `observability` fixture's Collector and GreptimeDB); the alert rules are `deploy/alerting/rules.yml`. In transit a record is durable only to the SDK's in-memory batch per pod, then to the gateway; the fixture's gateway queues on `file_storage` so its own restart loses nothing |

> All five overrides are **wired and verified** (`prod-render-check` legs 10–11 + the OTel decoupling assert:
> no in-cluster DNS leaks into app env when externalized);
> external-Vault keeps every app reading the store under its own login, with no plaintext fallback, **and TLS
> verification on for an https Vault** in every reader (the services' own client and ESO);
> the external-secrets operator owns the infra + observability Secrets — the object store's secret key + Postgres
> password come from Vault, only the non-sensitive S3 access-key id stays templated). The
> `values-prod.yaml` EXTERNALIZE block shows the full set.
>
> No credential is a chart value ([[XC-004]]): the render refuses one by name, and a real deployment
> with the dev OpenBao is refused. Every credential comes from the store, through ESO (a prerequisite) or the
> service's own login to it.

## Data lifecycle — what's permanent vs transient
The S3 store is permanent **infrastructure**; the *data within it* has a lifecycle:

- **Every governed table** is a Lance table with immutable versions; old versions age out under the table's
  maintenance policy. The **maintenance** service runs version expiry (`cleanup_old_versions`) in each table's pass,
  held a short delay after a commit and at least once every `maintenance.queue.recheckHours` (ADR 0198), and the trash
  purge, the orphan scan and cross-store reconcile in its hourly audit and daily scan, honouring protection. It rewrites no
  data: compaction and index builds are a bring-your-own job's, committed through `version/create` (ADR 0162).
- **`gold` + the catalog's registered tables** are what downstream consumers are anchored to.
- **The commit feed** is the commit topic's stream, kept `nats.streamMaxAgeSeconds` (default seven days). Provenance
  is kept for good as rows of the catalog's database (a declared input is never deleted, ADR 0231), and answered at the
  catalog's `upstream`, `downstream` and `provenance` doors; a lineage tool is a client's, which reads the feed with an
  account of its own.

So: a long-lived lakehouse with provenance, and a version-expiry lifecycle that keeps history bounded.

## Backup strategy
- **Lakehouse (S3)** — the highest-value asset. In prod: an external object store with versioning +
  cross-region replication + lifecycle rules. In-cluster: `backups.volumeSnapshot` (off by default) snapshots the RustFS
  fixture's data PVC (`VolumeSnapshot` on a CSI StorageClass). Lance datasets are immutable-versioned on disk, so an object-store snapshot is consistent.
- **The Postgres** (the catalog's database and OpenFGA's) — the platform's: its dumps, WAL archiving and PITR. rask
  ships no database backup, and the development `postgres` fixture has none. Every record the catalog keeps is a row there
  (ADR 0230), so the databases and the object store are restored together. What rask gives is the restore point both
  databases and the object store must make together, one point inside the read-only window, and its procedure, whose
  logical form `make backup-restore` proves ([RUNBOOK-restore.md](runbooks/RUNBOOK-restore.md)).
- **The secret store** — the platform's own backup; secrets are also re-derivable from the source of truth the
  operator populates from. The dev OpenBao fixture holds nothing its seed cannot write again.
- **NATS** — transient; no backup needed (a follower identifies an event by its id, so a replayed event is read
  once).

**Known open gaps in the in-cluster path** (accept the loss window or externalize — see
[docs/adr/0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md "P4/P7"](adr/0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md) and [RUNBOOK-restore.md](runbooks/RUNBOOK-restore.md)):
- **RPO/RTO are undocumented**, and nothing verifies the lakehouse `VolumeSnapshot` actually succeeds (the
  empty `snapshotClassName` is a per-cluster value) — confirm both on your cluster before trusting the
  snapshot leg.

## Prod profile
`deploy/values-prod.yaml` is a starting overlay — it flips the safe-by-default-off prod switches (the
platform's secret store, governance on, the cluster route on the platform's Gateway) and turns the in-cluster OpenFGA and Postgres off in favour of
the platform's (`openfga.enabled: false`, `postgres.enabled: false`). Apply with `helm upgrade … -f chart/values.yaml -f deploy/values-prod.yaml`.
