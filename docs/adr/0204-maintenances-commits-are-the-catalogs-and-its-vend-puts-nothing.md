# 0204. Maintenance's commits are the catalog's, and its vend puts nothing of a table (2026-11-12)

**Status:** accepted, amended by
[ADR 0238](0238-each-tables-orphan-check-deletes-the-residue-above-its-listing-floor.md): the disarm is the one maintainer door
left.

## Context

Lance puts a commit's compare-and-swap in the object store (`lance_docs/lance/format/table/transaction.md` § Commit Protocol). So
every commit goes through the catalog, with an author, only if no credential the catalog vends can put a final manifest. The write
tier cannot. Lance's `cleanup_old_versions` issues no put, so maintenance needs one only for a commit of its own: the disarm of
Lance's commit-path cleanup, which removes a table's `lance.auto_cleanup.*` keys.

## Decision

1. **The maintain tier gets and deletes, and puts nothing of a table.** An explicit deny keeps every delete off `_refs/`.
2. **Maintenance's one commit is the catalog's**, at `POST /management/v1/table/{id}/maintenance/disarm`, which asks
   `can_maintain`.
3. **The commit reconciler exempts a pure disarm alone.** Every door makes it before its own commit and it deletes nothing, so it
   needs no author. Any other config commit has a recorded author or is counted unauthored.

## Consequences

- Only the catalog's own credential and the store's root can put a final manifest.
- A maintenance pod holding a vend can still delete what a cleanup deletes on the table it was vended. The history hold and the
  refusals before a pass bound that.
- Maintenance disarms only a table it was vended for, so a held table keeps its keys until a door's commit disarms it.
