# 0197. Maintenance writes only under a vend, and no workload holds a store key (2026-11-08)

**Status:** accepted, amended by
[ADR 0204](0204-maintenances-commits-are-the-catalogs-and-its-vend-puts-nothing.md) (the maintain vend puts nothing) and by
[ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (the records it names are rows of the catalog's database,
and maintenance writes its own as its own database role).

## Context

A compromised maintenance pod must not be able to defeat an erasure or a hold. A static key that may delete on every bucket
defeats both, and a per-table vend narrows nothing while such a key exists. OpenFGA has no per-tuple access control either: a
client allowed to write one tuple may write any, and could lift a hold through the catalog's own doors by granting itself a rung.

## Decision

1. **Every workload's store identity is its projected ServiceAccount token**, exchanged for a session whose policy its subject
   names, as the catalog's is ([ADR 0170](0170-the-catalogs-store-identity-is-its-serviceaccount.md)).
2. **Maintenance's own identity reads the estate and writes nothing of it.** Every write it makes on a table is under a vend the
   catalog judged for that table.
3. **The maintain vend denies every delete on `_refs/`.** A tag exempts its version from cleanup and a branch keeps its files, so a
   credential that writes a ref could unpin a version a hold keeps. A table whose policy keeps its whole history is refused the
   maintain tier, 409 code 19.
4. **The trash is the catalog's to end, and maintenance deletes only a due record's bytes.** Four doors under
   `/management/v1/trash/{kind}/{uuid}`, each open to maintenance's estate role alone:
   - `POST …/release` revokes the object's grants once its record is past its deadline, and announces each revocation;
   - `POST …/credentials` vends a session that lists and deletes that one record's bytes;
   - `DELETE …` ends the object and frees its name, once the record's place holds nothing;
   - `POST …/refusals` notes a refusal maintenance met.

   The catalog judges each on its own reads. A session able to write the record the catalog judges its next vend by could point it
   at another table and be vended that table's bytes.
5. **Maintenance holds no OpenFGA credential.** It reads the grant census and asks for its three repairs (a ghost's grants, a
   tenancy edge, the link of a table or namespace to its container) at `/management/v1/grants`, and the catalog judges every candidate again on its own reads.
6. **Objects are written and deleted by key**, through the object client. A filesystem layer that creates a key's parents as
   markers writes outside what a session scoped to the keys may write.

## Consequences

- A compromised maintenance pod reads the estate and, beyond its own rows, reaches only what a vend the catalog judged reaches: the
  version history of a table that is not held, and the bytes of a trash record that is due. Deleting versions of the table it was
  vended for is what cleanup is.
- Each reclaimed record and each maintained pass costs an STS session.
- A record whose place and data directories make a session policy longer than STS takes is refused the vend, the refusal is noted,
  and the record is kept.
