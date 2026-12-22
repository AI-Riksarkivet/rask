# 0146. An expired drop releases its grants and its name (2026-10-10)

**Status:** accepted, amended by [ADR 0197](0197-maintenance-writes-only-under-a-vend-and-no-workload-holds-a-store-key.md)
(the catalog releases the record, asked by maintenance), by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (the trash is columns of the object's row) and by
[ADR 0173](0173-tables-and-namespaces-are-keyed-by-a-minted-uuid.md) (the name is free from the drop, so expiry frees
nothing further).

## Context

The namespace spec has no undrop. DeregisterTable leaves a table's content in storage, which the directory catalog keeps
"for potential re-registration" (`lance_docs/ns_catalog/catalog/dir/index.md`), and DropTable deletes the data, possibly
later under a transaction id. rask's recoverable drop is a deregister plus a trash record, and its undrop is a register.
The dropped table keeps its grants so that an undrop restores them. Without an expiry, a drop nobody undoes keeps those
grants for as long as the purge has not run, and the purge ships off.

## Decision

- A recoverable drop is a DeregisterTable whose data stays for re-registration until `expires_at`. From then on the
  table is in DropTable's state: an undrop is refused 409, and its data waits for the purge.
- After `expires_at` maintenance has the catalog release the record: the object's tuples are revoked, each announced as
  `grant_revoked`, and the record is marked expired.
- The release settles for 15 minutes past the deadline (`maintenance.services.trash_release`). An undrop admitted just
  before the deadline registers the table before it clears the record, and a revoke landing between the two would leave
  the restored table ownerless.

## Consequences

- A table nobody can recover holds no grant.
- A drop past its grace period is not recoverable, even while its bytes still exist.
- A table created again under the name gets a directory of its own, so it never resolves to the expired table's bytes.
