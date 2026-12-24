# Maintenance jobs: running what the due list names

The lakehouse compacts and indexes nothing itself (ADR 0155, ADR 0162). Maintenance measures each table after its
commits and lists what is due on it. The work runs on the caller's own compute, a *backend*, and every commit the
backend makes is judged by the catalog at `version/create`. This page is the contract such a backend follows. No rask
code is needed to read it.

## The call

```
GET /api/catalog/management/v1/maintenance/due?limit=<n>[&page_token=<token>]
Authorization: Bearer <token>
```

A page may be short, or empty, while more tables are due: read on until an answer has no `page_token`. The list holds the
tables the caller holds `can_maintain` on (the maintainer rung, which an owner keeps). Each entry
carries what made the table due (`compaction`, `indices`), the policy record that governed it, the version it was
measured at, and `jobs`:

```json
{
  "table": "acme$raw$scans",
  "version": 41,
  "jobs": [
    {"table": "acme$raw$scans", "operation": "optimize_indices", "options": {"index_names": ["id_idx", "ts_zonemap"]}},
    {"table": "acme$raw$scans", "operation": "compact", "options": {"target_rows_per_fragment": 1048576}},
    {"table": "acme$raw$scans", "operation": "optimize_indices", "options": {"index_names": ["ts_zonemap"]}}
  ]
}
```

A job is Lance's own job format, the one the `lance-table-maintenance` skill defines (`references/operations.md`):
`table`, `operation` and `options`, with only the options the work needs. An absent option means Lance's own default.
`table` is the table's catalog id, as the list names it now (a rename shows the new name).

| `operation` | Lance call | Options the list may set |
| --- | --- | --- |
| `optimize_indices` | `dataset.optimize.optimize_indices(**options)` | `index_names`, always set; `num_indices_to_merge`, when the index's segments are to be merged |
| `compact` | `dataset.optimize.compact_files(**options)`, or the distributed `Compaction.plan`, each task's `execute`, then `Compaction.commit` | `target_rows_per_fragment`, when the winning maintenance policy sets one |

No job is a `cleanup`. Reclaiming old versions is maintenance's own expiry, under the table's retention policy. Whatever
the policy says, a version is kept until every credential the catalog vended while it was current has expired
(`vending.ttlSeconds`), so `retain_versions` alone keeps more than its count while commits come quickly.

The list measures a table's main history only: what a branch's own fragments and indices need is not listed.

## The order is part of the contract

Run a table's jobs in the order listed, and stop that table at the first job that fails, because each job assumes the
ones before it ran. The order is the one Lance needs, measured on pylance 15.0.0 (2026-12-03):

1. **Index updates before the compaction.** A compaction merges only fragments that the same index segments cover.
   A table of 3,200 indexed rows in 32 fragments plus 800 unindexed rows in 8 fragments compacts to 1 fragment once its
   indices are updated, and to 2 when the compaction runs first. An index whose segments are to be merged carries
   `num_indices_to_merge`. An IVF_FLAT index in 2 segments kept the compaction at 2 fragments until its segments were
   merged.
2. **The compaction.**
3. **An update of each index a compaction leaves behind.** A compaction leaves a ZoneMap, BloomFilter, Fm, Json (and,
   per Lance's skill, RTree) index uncovering every row it rewrote. The list names these indices in a last
   `optimize_indices`. BTree, Inverted and NGram indices follow the rows and are not named.

Once a table's jobs have run, the next pass maintenance makes after their commits finds nothing due, and the table
leaves the list.

## How a backend runs a job

- **Open the table through the catalog's namespace, never by its storage URI.** Connect a REST namespace
  (`lance_namespace.connect("rest", {"uri": "<catalog>/api/catalog", "headers.Authorization": "Bearer <token>"})`), and
  open the table with `lance.dataset(namespace_client=…, table_id=job["table"].split("$"))`. The catalog then vends the
  credentials and every commit goes through `version/create`. A dataset opened by its URI commits past the catalog, and
  the store refuses it.
- **Read the token again for each request.** A namespace connected with one token, as above, keeps it, and a pod's
  projected token expires, after an hour by default. A commit sent after that is answered 401 and does not land: Lance
  reports that it "may or may not have been applied". The job's work is lost, and the job stays on the list. Give the namespace a `DynamicContextProvider` instead
  (`lance.namespace.RestNamespace(uri=…, context_provider=…)`), which Lance asks before each request, and answer
  `{"headers.Authorization": "Bearer <the file's token now>"}`. A key spelled `header.<name>` there is dropped without an
  error. `TokenFile` in `scripts/maintain_due_tables.py` is a working example.
- **Rungs.** Every job needs `can_get_metadata` and a vended read to open the table. On top of that:
  - a `compact` commits a `ReserveFragments` and a `Rewrite`, each judged at `can_maintain`;
  - an `optimize_indices` commits a `CreateIndex` that updates indices the table already has (same name, fields and
    type), judged at the maintainer rung or the writer rung, either one.

  A new index, an index replaced by another type and a dropped index stay the writer's. So a backend that holds
  `reader` and `maintainer` runs every job the list hands it, and cannot add, change or delete a row.
- **Concurrency.** Run one table's jobs one at a time. A commit that loses a race to another writer is refused 409, and
  Lance's own retry handles it, or the backend asks the list again.
- **A failure** leaves the table's record on the list. Maintenance measures the table again after any commit and at
  least every `maintenance.queue.recheckHours`, and the record then names the jobs still due.

The rask repository ships one such backend for a development estate with none: `make maintain-due`
(`scripts/maintain_due_tables.py`), run by a person with their own bearer. A scheduled backend is a client's, built in
its own repository.

Lance's `lance-table-maintenance` skill submits jobs through its own `maintain.py`, whose default backend opens a table
by its URI. On a governed table only its read-only health check (`doctor.py`) applies, and a job is run by a backend
that opens the table through the namespace, as above.
