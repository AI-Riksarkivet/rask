# 0093. A writer cannot rewrite a table's provenance (LH-208, 2026-10-05)

**Status:** accepted, amended by [ADR 0156](0156-the-audit-grilling-amends-0155.md) and
[ADR 0212](0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md): the platform names no column of
a table, so the provenance columns this record protected by name are ordinary columns.

**Problem.** Changing table metadata and columns are writer operations in the spec, so the spec puts no fence around what a
table's provenance and its row identity rest on.

**Decision.** `catalog.core.provenance_guard` reserves two things at every write door.

- **Schema metadata under `lineage.*` and `rask.*` is the platform's.** Setting or deleting such a key is refused 400,
  whether it arrives as a metadata update, in a create's properties or in a payload's Arrow schema. An overwrite keeps the
  table's own schema metadata, because Lance takes an overwrite's schema from its payload and a bare payload would erase
  it.
- **The primary key may not be dropped, renamed or re-typed**, and neither may an ancestor of a nested key. The key is
  found by its field metadata (`lance-schema:unenforced-primary-key`), not by a column's name.

Lance accepts all three changes to the key. A drop leaves the table with none, a re-type strips the key's metadata and
issues a new field id so that a merge without named keys fails, and a rename moves the name a pipeline merges on.

**Readers do not trust what a writer could forge.** Maintenance names a dataset by what its location resolves to, and an
external blob base is read from the manifest.

**Not covered.** `register` attaches a dataset whose metadata the catalog did not write. It cannot refuse `lineage.*`,
because a table registered again carries the catalog's own stamp.
