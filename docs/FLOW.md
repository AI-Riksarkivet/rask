# End-to-end flow — what happens to a write, in order

The single read-this-first narrative of how data enters the lakehouse, moves between tables and is traced. Each step
links to the deep doc for its subsystem. The lakehouse runs no ingest, no stage, no training and no engine
([ADR 0154](adr/0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md),
[ADR 0155](adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)): every write below is a client's, and the
lakehouse governs, records and announces it.

```
 a client (the user's pipeline, on its own compute)
   │  namespace doors: CreateTable / InsertIntoTable / MergeInsertIntoTable / DeclareTable / RegisterTable
   ▼
 catalog ── authorizes (OpenFGA), commits the Lance write, records its run and inputs as provenance rows,
   │        announces it ──pub(lineage.events.v1)──▶ the commit feed (GET /management/v1/commit-events)
   │        and answers a table's upstream, downstream and a version's run
 the user's pipeline (on its own compute) reads one table, writes the next through the catalog naming its run and
   │  inputs; and again for each table it derives
   ▼
 maintenance ── per-table passes on a work queue: expires versions, lists due work; audit, orphan scan, purge ── emits maintenance lineage
```

## 1. A client writes, through the catalog

Data enters only through the catalog's Lance Namespace doors (`CreateTable`, `InsertIntoTable`,
`MergeInsertIntoTable`, `DeclareTable` + vended credentials, `RegisterTable`; `lance_docs/ns_catalog/spec.yaml`). The
writer is a client: the deployer's ingest job on its own compute (a bring-your-own client job), or a user's
pipeline moving data between tables, as the live lane `tests/e2e-py/test_a_bring_your_own_pipeline_runs_end_to_end.py`
does with stock clients: pylance seeds a namespace named `bronze` and the lance-namespace client derives one named `silver`, which
declares the run rule (`rask.requires_run`). Each door authorizes the caller on OpenFGA, and the write judge applies the
run rule, before it commits.

→ [`WRITE-GOVERNANCE.md`](WRITE-GOVERNANCE.md) · code: `services/catalog`

## 2. The catalog announces the commit

The catalog announces every committed write as an OpenLineage event on `lineage.events.v1`: a write of rows (`insert`,
`merge_insert`, an overwrite, a create that holds rows), and any that names its inputs, as a `COMPLETE` `RunEvent`, and
every other change of a table's definition (a create without rows, a drop, a register, a declare, a change of its columns)
as a `DatasetEvent`. The event names the table, the Lance version the write produced, the branch it
landed on, the project and the verified author, and it is signed with the catalog's key.

→ [`LINEAGE.md`](LINEAGE.md#signed-events-the-rask_signature-facet) · code: `services/catalog/src/catalog/core/lineage_emit.py`

## 3. The catalog keeps its provenance

With the event each commit owes, in the same transaction, the catalog writes the commit's run, job, author, table,
ref and version, and each input table at its version, as rows of its own database (`rask.provenance`,
`rask.provenance_links`); the inputs a door declared before the commit are kept for good (`rask.provenance_declared`).
A table's upstream and downstream (`GET /management/v1/table/{id}/upstream`, `/downstream`) and the run behind one
version (`/provenance`) are answered from those rows, each table judged on `can_get_metadata`
([ADR 0231](adr/0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md)). A full lineage graph
(run history, column lineage) is a client's tool, which follows the commit feed.

→ [`LINEAGE.md`](LINEAGE.md) · code: `services/catalog/src/catalog/services/provenance.py`,
`services/catalog/src/catalog/api/v1/endpoints/table_lineage.py`

## 4. The user's pipeline moves the data on

The user's pipeline reads a table, transforms on its own compute, writes the next table through the catalog's doors
(step 1 again), naming its run and inputs so the catalog records what the output derives from. A pipeline outside the estate learns of a committed
write by following the catalog's commit feed (`GET /management/v1/commit-events`) forward with its own token; the NATS
topics are internal. Under
the run rule the write itself carries the run and its inputs (the spec `Context` headers, stamped by the catalog as
`rask.*` transaction properties: ADR 0156 C2, LH-225, #180).

→ [`COMMIT-EVENTS.md`](COMMIT-EVENTS.md)

## 5. Maintenance — data lifecycle

The maintenance service (`services/maintenance`) decides and rewrites nothing (ADR 0162). Its replicas share a NATS
JetStream work queue that holds one task per table (ADR 0198): a commit holds its table's pass a short delay out
(`maintenance.queue.commitPassDelaySeconds`), and each pass schedules the table's next, at least once every
`maintenance.queue.recheckHours`. A pass expires the table's old versions once 20 are reclaimable
(`MAINTENANCE_MIN_VERSIONS_TO_EXPIRE`), checks the files its commits recorded, and records whether a compaction or an
index optimize is due (`GET /management/v1/maintenance/due`). The hourly audit runs the cross-store drift report and its
repairs, and the daily scan adds the orphan scan, the listing floors and the trash purge. Each expiry that reclaims
versions gets a versionless `expire_versions` maintenance run report, a signed row the catalog's relay publishes on
the commit topic, so the work shows up in the feed; a report no row holds is lost and counted, and the run stays on the
`lance.audit` trail.
Compaction and index builds are a bring-your-own job's, on its own compute, committed through `version/create`, which
judges them.

→ [`DURABILITY.md`](DURABILITY.md) · code: `services/maintenance`

## 6. Recovery & drift

- **Recovery:** `restore_table` rolls a dataset to any retained Lance version; the feed records the version each
  write produced.
- **Drift:** a crash between the Lance commit and its row of events owed loses that write's announcement; the
  catalog's commit reconciler (the `catalog-commit-reconcile` timer) reads the version log of each table a door filed a
  commit for, after its mark, and announces every version of the last day that the catalog's database holds no provenance
  row of and whose author it recorded (LH-497, #641, ADR 0231); the
  `catalog-commit-walk` timer does the same over every claimed table, and counts a version committed past every door.

→ [`LINEAGE.md`](LINEAGE.md), [`DURABILITY.md`](DURABILITY.md)
