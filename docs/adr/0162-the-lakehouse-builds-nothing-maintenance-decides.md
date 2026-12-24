# 0162. The lakehouse builds nothing: compaction and indexing commit through `version/create`, and maintenance decides (2026-10-15)

**Status:** accepted, amended by [ADR 0163](0163-an-erasure-is-an-obligation-a-job-fulfils-and-the-catalog-verifies.md)
(an erasure's rewrite is a job's too), [ADR 0198](0198-maintenance-is-driven-by-commits-and-a-clone-keeps-its-source-by-a-tag.md)
(a clone keeps its source by a Lance tag, and a commit queues its table's pass) and
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (the due list is rows).

## Context

A stock client's compaction or index build commits through `version/create` like any other commit
([ADR 0157](0157-stock-clients-commit-through-managed-versioning.md)), so neither needs a door of its own. A build inside
a catalog pod puts column-sized memory on the pod that serves every request, and a size cap only moves where it fails.

## Decision

1. **The lakehouse builds nothing.** Compaction, index creation and index optimize run on the caller's compute and commit
   through `version/create`. `CreateTableIndex` and `CreateTableScalarIndex` answer 406 `Unsupported` naming that path.
2. **`version/create` judges each such commit**, because Lance itself commits a rewrite that loses rows, one that
   duplicates rows under a stable row id, and an index naming a base or an empty directory (measured on pylance 13.0.0).
   - A compaction makes two commits, `ReserveFragments` then `Rewrite`. Both need `can_maintain` and no writer rung: a
     compaction changes how a table is stored, never what it says. `ReserveFragments` may only advance
     `max_fragment_id`. A `Rewrite` keeps every row, by stable row id where the table has them and by count otherwise,
     and passes the compaction gate (`lakehouse.compaction_gate`).
   - A `CreateIndex` changes no data. Each new segment lives under the table's own `_indices/<uuid>/`, through no base,
     with every file it declares present at its declared size, and the index must open. Only a vector index that covers no
     fragment may have no files: Lance writes it so where there are too few vectors to train on, answers queries by
     scanning, and trains it in a later `optimize_indices` (pylance 15.0.0). The due list leaves out a PQ index
     that covers nothing until the table holds the 256 rows that train an 8-bit codebook. An index covers fragments the
     table held at the version it was built on, or that a segment of the same index already covers: Lance leaves a
     deleted fragment in a segment's bitmap.
   - A segment the table holds is described as it was: name, fields, type, base and files. Its bitmap may lose fragments.
     It gains only a new fragment whose rows it covered, with the indexed values unchanged, and only where it stores
     stable row ids. Lance itself does that to an INVERTED or IVF segment in a `Rewrite` and in an `update` of other
     columns (pylance 15.0.0).
   - No segment covers a fragment where the commit writes the indexed column to another data file, since Lance would answer
     with the old values (`lance_docs/lance/format/index/index.md` § Creating and Updating Index Segments). Every path of
     pylance 15.0.0 takes the fragment out, except an `Update` committed by hand without `fields_modified`. A
     `DataReplacement` with `data_change=False` keeps it, and its values are compared.
   - What a new index's files hold is not judged: whoever may commit an index can leave rows out of it, and queries that
     use it then miss them.
   - A `Restore` adds no index: its index section is, byte for byte, that of the version it names, as Lance writes it.
   - A new index needs the writer rung. An update of an existing one needs `can_create_version`, which a maintainer also
     holds: every index it adds keeps the name, fields and type of one the table has, and every segment it removes is
     one of those indices'. Without this a job holding the maintainer rung could not run the index update its own
     compaction needs, and the table would stay due.
3. **Maintenance decides.** It keeps one due record per table that needs work, listed at
   `GET /management/v1/maintenance/due` to a caller holding `can_maintain`. The list is advisory, not a gate. Each record
   carries `jobs` in the format of Lance's own maintenance skill, in this order: the due indices' `optimize_indices`, then
   `compact`, then an `optimize_indices` of each index a compaction leaves behind. It never carries a `cleanup`.
   `docs/MAINTENANCE-JOBS.md` is a backend's contract.
4. **Version expiry is commit-driven.** A commit has its table expired once the table holds `minVersionsToExpire`
   reclaimable versions, a compaction's commit included. A version is kept, whatever the policy says, until every
   credential the catalog vended while it was current has expired (`vending.ttlSeconds`), since a reader reads on such a
   credential. The nearest policy wins whole: a table owner's own policy governs the table over a hold set on a namespace
   or project above it.
5. **What stays in the lakehouse** only lists and deletes: expiry, trash purge, the orphan check, reconcile and
   protection in maintenance, and `maintenance/preview` and `maintenance/run` in the catalog.

`lance_docs/lance/guide/indexing.md` § Compaction and Rebuilding advises compacting before optimizing indexes. That holds
for rebuilding stale row addresses. Measured on pylance 15.0.0, 32 indexed and 8 unindexed fragments compact to one when
the indices are updated first and to two otherwise, so the due record puts the index update first.

## Considered options

- **A bounded build in the catalog's pods.** Rejected by the owner: it is fatal-intensive work on the pod that serves
  every request.
- **Catalog doors for compaction plans and commits.** `version/create` already judges what a stock client commits, and a
  second door would be a second judge.
- **The job as writer and maintainer.** A writer could commit rows, which a compaction never needs.
- **Expiry on a clock alone.** A busy table would keep versions until the next tick, whatever its rate of writes.

## Consequences

- A table nobody compacts keeps growing fragments; the due list shows it.
- An index is built, rebuilt or re-tuned by its owner's own compute.
- A compaction job's commits are judged and its puts are not: on a table it maintains it can put over a committed data
  file, as a writer can.
