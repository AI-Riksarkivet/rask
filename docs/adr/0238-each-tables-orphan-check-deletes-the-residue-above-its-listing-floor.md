# 0238. Each table's orphan check deletes the residue above its listing floor (2026-12-20)

**Status:** accepted; supersedes the first ruling of
[ADR 0066](0066-four-rulings-on-the-lakehouse-s-unblocked-rows-owner-2026.md) (a no-op commit raises a listing floor) and amends
[ADR 0204](0204-maintenances-commits-are-the-catalogs-and-its-vend-puts-nothing.md) (its floor door is gone).

## Context

A stock client that loses a commit race leaves its `_transactions/` file, and the `_deletions/` files it wrote, behind
(`lance_docs/lance/format/table/layout.md` § File Naming Conventions). No manifest references them. `cleanup_old_versions` lists those
two directories only up to the commit time of the earliest retained manifest, the listing floor, so a file written after that commit is
never deleted by Lance. `data/` and `_indices/` are listed past the floor and are Lance's own to reclaim.

Three things make a direct delete sound:

- **The rule is Lance's, not rask's.** A file no version references is removed once it is 7 days old, "its age is the only evidence
  that no operation still owns it" (`lance_docs/lance/guide/read_and_write.md`). The check applies that rule to the two directories
  Lance does not list.
- **The age is the store's.** An object's stamp is read against the `Date` the store answered the listing with, so a pod whose clock
  runs ahead deletes nothing young.
- **The delete is the catalog's to allow.** It runs under the table's maintain-tier vend, which puts nothing, and which the catalog
  refuses for a table whose policy keeps its whole history.

## Decision

- **Each table's orphan check deletes the stranded `_transactions/` and `_deletions/` files** the store's clock puts past
  `maintenance.orphanCheck.unreferencedGraceSeconds` (default Lance's 7 days). It deletes nothing on a table that keeps its whole
  history, nothing while any file is undecided, and nothing when the catalog withholds the vend.
- **A check that deletes every stranded file doubles its interval**; one that leaves any holds the next check at a day. The alert
  `MaintenanceOrphansStranded` fires only for files past their grace that could not be deleted.
- **No commit raises a listing floor.**

## Consequences

- A grace below Lance's 7 days trades that protection for disk: an operation that wrote a file and has not committed within the grace
  loses it. The chart refuses a grace under an hour, the longest the catalog lets a commit attempt hold an uncommitted file.
- A table whose policy keeps its whole history keeps its residue.
- A stranded file of a kind the check never deletes holds the table at a daily check and pages nobody: a staged manifest, which the
  table's pass reclaims, or a key outside Lance's directories.

## Considered options

- **A metadata-only commit that raises the floor**, so that Lance's cleanup lists the residue: it costs a version per raise and a door
  of its own, and reclaims nothing until the manifests beneath the raise are cleaned, which a table that keeps many versions never
  does.
