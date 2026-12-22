# 0107. Keep the catalog DIY, not Lakekeeper, Gravitino, Unity or DuckLake (2026-09-02)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (the catalog keeps its
governance records in Postgres, so needing a database is no longer an argument against another catalog).

Three choices of the owner's are fixed before this one: Lance is the only table format, OpenFGA decides authorization, and
lineage follows the OpenLineage spec.

## Context

A catalog governs the identity of objects, coordinates commits, and runs the machinery around both: tasks, retention,
tenancy. Under one closed format the middle one changes character. Iceberg puts the commit pointer in the catalog, so an
Iceberg catalog must coordinate commits. Lance commits in the object store, by put-if-not-exists on the manifest, and
offers the catalog a choice: stay out of the commit path, or become the manifest store through `CreateTableVersion`. Only a
catalog that understands Lance can take the second.

Measured 2026-07-24 against the Lance Namespace spec, which has 54 operations:

| catalog | what it gives a Lance table | managed versioning |
| --- | --- | --- |
| Unity OSS, Apache Polaris, Iceberg REST | the spec's eight basic registry operations, with the table an opaque pointer | no |
| Lakekeeper 0.13.1 | a generic table: identity, governance, vending, soft delete, protection; no commit coordination | not in its API |
| Gravitino ≥ 1.1.0 | a Lance REST facade serving 15 of the 54; no versions, tags, branches, indices, transactions or data operations | no |
| DuckLake | nothing: its data files are Parquet by specification | not applicable |

What Lance adds, such as tables over several bases, branches and blob v2, lives in the format, and is governed only if the
catalog understands the format. None of these does.

## Decision

Keep rask's catalog, and keep it Lance-aware.

- The public surface is the Lance Namespace REST spec, with managed versioning and governance on `CreateTableVersion`.
  Everything rask adds sits under `/management`.
- Lakekeeper is a design reference, not a substrate. Gravitino is a conformance check for the operations it serves.
- Versioning belongs to the format and is governed by the catalog: branches and tags are exposed under authorization, and
  no catalog-level versioning (Nessie, lakeFS) is added.

The decision is conditional. A catalog of our own that serves only the registry floor is worse than Lakekeeper, which does
the floor better. rask earns it with governance no other catalog has: governed commits on the spec's path, credentials
scoped per base, holds for clones and branches when versions are reclaimed, rules for blobs per base, and lineage that
carries branches and clones.

## Consequences

- Putting Lakekeeper under rask means two hierarchies, one a drifting cache of the other, and two authorization models or
  the loss of rask's (time-boxed grants, notification rights, and rights on branches, tags and restore have no place in
  Lakekeeper's). It also means a Rust codebase to extend, and Lance reached only through a wrapper table.
- The risk of building is capacity, not architecture: the format-aware work is large and the spec moves. If it cannot be
  committed to, the coherent alternative is Lakekeeper for the registry beside a thin rask service for commits and blobs,
  at the price of two catalogs.
- Lineage stays rask's under every option, since none of the candidates is a lineage store.
- Owning the catalog means owing what Lakekeeper ships: conditional writes, task records, storage profiles, a proven
  purge.
