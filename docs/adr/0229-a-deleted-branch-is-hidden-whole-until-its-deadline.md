# 0229. A deleted branch is hidden whole until its deadline (2026-11-24)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): the record of a hidden branch
is a row of the catalog's database, `rask.hidden_branches`.

## Context

A dropped table or namespace is kept for its warehouse's grace period. A branch destroyed outright is the one deletion with no way
back.

Lance describes a branch as a reference file (`_refs/branches/<name>.json`) and a directory (`tree/<name>/`)
(`lance_docs/lance/format/table/branch_tag.md`), and offers no way to keep a deleted one. The rest is measured on pylance 14.0.3,
and is to be measured again when pylance moves:

- `branches.delete` removes the directory. A branch created again at the same version has the parent's rows and none of the commits
  made on the deleted one.
- With only the reference file taken away, `branches.list()` no longer names the branch, and putting the file back restores it with
  its commits.
- A hidden branch no longer holds the version it was cut from, so a cleanup of the parent can break it. A tag on that version
  prevents this.
- With `a`'s reference file away, `a/b` can be created, and a later delete of `a` leaves its directory behind.

## Decision

1. **Where the table's warehouse has a grace period, a branch delete hides the branch.** The catalog records the reference file's own
   text, tags the version the branch was cut from with a tag no door writes or deletes for a caller, and only then deletes the
   reference file. A delete that stops before that leaves the branch standing. It runs inside a hold on the table that excludes a
   branch create, a restore, another such delete and every reclaim. With no grace period the delete destroys the branch.
2. **A hidden branch is a missing one at every door, and its directory is still held.** Opening it answers 404 code 22. A create under
   its name, around it or inside it answers 409.
3. **`POST /management/v1/table/{id}/branches/restore`** puts the reference file back, releases the tag and ends the record, for the
   branch named and each hidden branch inside it, until the deadline. It asks the delete's rung, `can_drop`.
4. **The `catalog-branch-trash` timer deletes each hidden branch past its deadline** with Lance's own branch delete, then the tag and
   the record.
5. **An erasure leaves no hidden branch, and none is made while one is in flight.** A hidden branch's bytes may hold the subject, and
   no ref names them for the job or the verification to judge. Recording an erasure deletes the table's hidden branches whatever their
   deadline, and an admitted verification deletes them again before it judges.
6. **A deregister deletes the table's hidden branches for good**, since nothing would end the directory or the tag afterwards.
7. **`?purge=true` destroys the branch at once**, as on a table's drop. `catalog.branchTrash.enabled` switches the hiding off without
   touching the table and namespace trash, because the hiding stands on measured Lance behaviour.

## Consequences

- A deleted branch comes back with every commit made on it, inside the grace period.
- A hidden branch's bytes stay readable to a credential vended for the table until the deadline, as a table's old versions do.
- While a branch is hidden, the version it was cut from cannot be deleted and outlives the parent's cleanup. Deleting the branch it
  was cut from answers 409, naming the hidden branch and its deadline.

## Considered options

- **Record where the branch was cut and create it there again:** it loses every commit made on the branch.
- **A mark in the catalog only:** a stock client lists branches from the store, so a deleted branch would stay in its listing.
