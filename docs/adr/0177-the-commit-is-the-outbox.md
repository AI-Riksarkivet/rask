# 0177. The commit is the outbox: every version names its author, and a lost announcement is made from the version log (2026-10-25)

**Status:** accepted, amended by
[ADR 0187](0187-a-re-announcement-is-signed-only-for-the-author-the-catalog-recorded.md) (only the author the catalog
recorded counts, never the stamp a version carries),
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (filings, authors and marks are rows) and
[ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) (a commit is announced when the
catalog's own provenance row names it).

## Context

The catalog announces a write after its commit, so a crash between the two loses the announcement while the version stays
committed: a follower never hears of the write and a pipeline never starts its next step. The version itself is not lost,
and Lance's version log keeps it.

Most Lance operations take no transaction properties of their own, so a door that wants to stamp a commit cannot simply
pass them (measured on pylance 13.0.0). A handle opened through a namespace that serves managed versioning does stage its
commit and hand the staged manifest over, for every operation.

## Decision

- **Every version names its author.** Each catalog door stamps the verified caller and the operation on its commit. For an
  operation that takes no properties, the door's plan is Lance's own call on a handle whose staged manifest is kept instead
  of finalized; the transaction read off it is committed with the stamp and finalized as exactly the next version. A stock
  commit has its verified caller recorded before the finalize, and one naming another author is refused.
- **An announcement's run id is derived from its commit**, a UUIDv8 over the table's uuid, the ref, its incarnation and the
  version, keyed by a secret the catalog alone reads. The original and every re-announcement are then one run. A key derived
  from public facts would let one table's writer claim another table's next ids. The key is never rotated.
- **A door files an entry before a commit it announces can land**, and answers 503 and commits nothing when it cannot. The
  `catalog-commit-reconcile` timer reads the tables the entries name, so an idle table costs nothing. It announces each
  version past the grace that has no record, signed for its author, and counts it on a paging counter.
- **An hourly walk of every table is the backstop** (`catalog.commitReconcile.walkPeriodSeconds`). It finds a version
  committed past every door, which no entry names.

## Consequences

- An announcement lost between a commit and its record goes out within one tick past the grace, under the same run id.
- Every door's commit goes through one more detached write and finalize.
- A racing column operation plans again on the version that won, instead of answering 409.
- A version committed past every catalog door, by a credential that can write a final manifest, pages within the walk's
  period and the grace, and is announced by nobody.
- A single write call that outlasts the 15-minute lease can land after its entry was removed; the walk finds it.
