# 0187. A re-announcement is signed only for the author the catalog recorded authorizing the commit (2026-11-01)

**Status:** accepted, amended by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): the record is a row of the catalog's database.

## Context

[ADR 0177](0177-the-commit-is-the-outbox.md) has every commit name its author, and the commit reconciler announces a lost
commit for that author. A transaction property proves nothing about a version no catalog door made: whoever can put a manifest
on the store can stamp any `rask.author`, and a registered table's history was written outside the catalog altogether.

A Lance commit is a put-if-not-exists on the object store, with no database transaction that knows who made it, so the catalog
keeps that record itself.

## Decision

1. **Every announced commit records the caller it was authorized for**, keyed by the table, the transaction and the version, and
   naming the ref it was made on. A record is written once. One held for another caller or another ref refuses `version/create`
   400 code 13, as does a staged commit naming no canonical transaction uuid.
   - A door's stamped commit and `version/create` record before the finalize, with the SHA-256 of the manifest the catalog judged
     and finalizes. An attempt that did not land deletes its record.
   - The create door's write of a new table records before the put of version 1, with the SHA-256 of the manifest Lance staged. A
     create that did not make the version deletes its record; one whose outcome is unknown keeps it.
   - An unkeyed append, which Lance commits in one call, records just after the version lands. A failure there is counted and logged,
     and the door still answers.
2. **The reconciler signs only for the recorded author**, for the transaction that version of that ref holds, and only when the
   manifest committed there is the one the record names. It never signs for the `rask.author` a version carries. Any other
   version of an announced operation is counted unauthored, pages, and is announced for nobody.

## Consequences

- A lost announcement whose author's grant was revoked since is still announced: the commit was authorized when it was made.
- A version committed past every door is announced for no one, whatever author it stamps and whichever transaction uuid it
  carries, because its bytes match no record.
- A crash between an unkeyed append and its record leaves that version unrecorded. If its own announcement was also
  lost, it pages as unauthored.
- Every announced commit costs one conditional write before it lands.
