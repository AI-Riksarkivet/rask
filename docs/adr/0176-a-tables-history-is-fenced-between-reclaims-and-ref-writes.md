# 0176. A table's history is fenced between reclaims and ref writes (2026-10-24)

**Status:** accepted, amended by [ADR 0179](0179-branch-creates-take-turns-and-leases-run-on-the-stores-clock.md) (a branch
create takes the fence alone) and by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (a hold is a row
of `rask.history_holds`, timed on the database's clock).

## Context

A tag pins a version against Lance's cleanup, and a branch keeps the files of the version it was cut from. Lance reads both
lists once, when `cleanup_old_versions` starts, and deletes against that listing. Nothing in Lance orders a ref written
while a cleanup runs with that cleanup. Measured on pylance 13.0.0, with a ref created a few milliseconds into a cleanup, 60
races each: the tag named a deleted version in 20 and the branch could not be read in 9.

Clients are vended no put under `_refs/`, so every ref a client writes passes through a catalog door.

## Decision

- **Reclaims and ref writes never overlap on one table.** Each takes the table's history hold before it acts. Holders of
  one kind share it, since the race is a ref written during a reclaim, never two of either kind. The reclaims are
  `maintenance/run`, `version/delete`, erasure verification and maintenance's expiry; the ref writes are the tag and branch
  doors and the erasure release.
- **A door the hold refuses answers 409, code 14**, and writes or deletes nothing. The caller retries.
- **Maintenance holds it only while it deletes.** A pass the hold refuses, or whose governing policy changed since it was
  planned, is skipped and tried again. A pass that deletes nothing holds nothing.
- **A hold lapses after 15 minutes** and is renewed while its work runs, so a holder that crashed fences its table for at
  most that long.

## Consequences

- A tag or branch written while its table is reclaimed answers 409 for as long as the reclaim runs, and a reclaim door
  answers 409 during a ref write.
- A reclaim that outlives its hold is unguarded from then on, and the log says so.
