# 0238. Each table's orphan check deletes the residue above its listing floor (2026-12-20)

**Status:** accepted; supersedes [ADR 0066](0066-four-rulings-on-the-lakehouse-s-unblocked-rows-owner-2026.md)'s
first ruling (the no-op commit that raises a listing floor, [[LH-094]]) and amends
[ADR 0204](0204-maintenances-commits-are-the-catalogs-and-its-vend-puts-nothing.md) (its floor door is gone; the
disarm is the one maintainer door). Source: the owner, 2026-12-20, on #909's load run at helm revision 282: "Ship #909,
then this"; row [[LH-642]] (#917).

## Context

A stock client that loses a commit race leaves its `_transactions/{read_version}-{uuid}.txn` file, and the
`_deletions/` files it wrote, behind (`lance_docs/lance/format/table/layout.md` § File Naming Conventions). No manifest
references them. `cleanup_old_versions` lists `_transactions/` and `_deletions/` only up to the commit time of the
earliest retained manifest, the listing floor, so a file written after that commit is never listed and never deleted
by Lance; `data/` and `_indices/` are listed past the floor from pylance 13.0.0 (lance #8944) and are Lance's own to
reclaim. #909's load run (`docs/load/2026-12-20-rev282.md`) left such files on every table it raced on.

ADR 0066 answered the floor with a metadata-only commit that raises it, so Lance's cleanup lists the residue on the
table's next pass, and ruled out rask deleting bytes "against a floor rule it derived itself". That answer cost a
version per raise, a stamp only one door could write, a follow-up pass, a second reading of floor and stamp off one
handle, a reconcile exception for an unannounced commit, and a door of its own; and it reclaims nothing until the
manifests beneath the raise are cleaned, which a table whose policy keeps many versions never does.

What makes a direct delete sound now, and did not then:

- **The rule is Lance's, not rask's.** An unverifiable file is one no version references, and "its age is the only
  evidence that no operation still owns it: by default Lance removes an unverifiable file only if it is at least 7 days
  old" (`lance_docs/lance/guide/read_and_write.md`, cleanup_old_versions). The check applies that rule, with that
  default, to the two directories Lance does not list.
- **The age is the store's.** It is read off a listing of the directory, the object's stamp against the `Date` the
  store answered that listing with (`lakehouse.storage.stored_objects.list_under_at`, ADR 0179), so a pod whose clock
  runs ahead deletes nothing young.
- **The delete is the catalog's to allow.** It runs under the table's maintain-tier vend (ADR 0197, ADR 0204), which
  gets and deletes on the table's prefix except `_refs/` and puts nothing, and which the catalog refuses for a table
  whose policy keeps its whole history.
- **What is deleted no reader can need.** A transaction file of a losing commit, or a deletion file only that commit
  named, is referenced by no manifest; a retained manifest's own files are referenced and never findings
  (`maintenance.services.orphans`).

## Decision

- Each table's orphan check deletes the stranded `_transactions/` and `_deletions/` files the store's clock puts past
  `maintenance.orphanCheck.unreferencedGraceSeconds` (`MAINTENANCE_UNREFERENCED_GRACE_SECONDS`, default 604,800 s,
  Lance's 7 days), under the table's maintain-tier vend. It deletes nothing on a table whose plan keeps its whole
  history, nothing while any file is undecided, and nothing when the catalog withholds the vend.
- A check that deletes every stranded file ends `reclaimed` and doubles its interval; one that leaves any ends
  `stranded` and holds the next check at a day. It counts `maintenance.orphans.removed`, and
  `maintenance.orphans.stranded` only for files past their grace it could not delete, which is what
  `MaintenanceOrphansStranded` pages on: a file within its grace is expected and pages nobody.
- The listing-floor raise is removed whole: `maintenance.services.floor`, `lakehouse.lancekit.listing_floor`, the
  catalog's `POST /management/v1/table/{id}/maintenance/floor`, its rung and models, the reconcile's exception for the
  raise's commit, and the chart's `maintenance.floorRaise` and `floorRaiseDryRun`.

## Consequences

- A grace below Lance's 7 days trades that protection for disk: an operation that wrote a transaction or deletion file
  and has not committed within the grace loses it. The development overlay sets an hour, so a load run's residue is gone
  by the next check; a transaction or deletion file is written moments before its commit.
- A table whose policy keeps its whole history keeps its residue, as it keeps every version.
- A stranded file of a kind the check never deletes holds the table at a daily check and pages nobody: a staged
  manifest until the table's pass reclaims it, and a key outside Lance's directories, which only a foreign credential
  can put, for as long as it stands. The check's log line counts it.
- The chart refuses a grace under an hour, the longest the catalog lets a commit attempt hold a file it has not
  committed; the worker's own setting has no such bound, since its tests age files in seconds.
- `maintenance.orphans.removed` is counted as each delete request lands, so a check the store stops part-way still
  counts what it removed.
- Staged manifests (`_versions/*.manifest-<uuid>`) are not this check's: a table's pass reclaims them
  ([[LH-529]]).
