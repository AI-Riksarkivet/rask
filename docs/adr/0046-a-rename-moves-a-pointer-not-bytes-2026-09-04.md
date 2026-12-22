# 0046. A rename moves a POINTER, not bytes (2026-09-04)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) (the rename is owed
on the table's row, which arbitrates concurrent renames and lets the catalog finish one a request left half done) and
[ADR 0191](0191-a-rename-is-one-renamed-dataset-and-a-commit-names-its-writers-run-as-parent.md) (a rename is announced as
one renamed dataset).

**Problem.** Copying a dataset to its new name makes a rename cost the size of the dataset, paid inside a request
handler. It also brings a half-made copy when the copy fails, a source delete that is not atomic, and a rewrite that
loses the version history.

**Decision.** A rename deregisters the source id and registers the destination id at the same location. No data byte is
read, written or deleted, and rows and versions are unchanged.

**Why it is servable.** The spec's `RenameTableRequest` carries identifiers and no location, so the operation is a remap.
In the V2 layout a table's directory is `<hash>_<object_id>` while the name resolves through the `__manifest` table, and
the spec says the `object_id` suffix "ensures uniqueness and aids debugging"
(`lance_docs/ns_catalog/catalog/dir/index.md` § *Manifest Table Directory*). It is a label, not a resolution path, so a
table may keep the directory of its old name.

**What follows.**

- Deletion protection gates a rename as it gates a drop, although no byte moves: a rename takes the table out from under
  the name it is protected at.
- A rename emits no drop marker. A drop says the data is gone, and it is still there.
- A V1 root-namespace table is refused 400. Its location is its name (`<name>.lance`), and the spec says renaming one
  "transitions to the V2 hash-based path naming", which is a relocation. No table reachable through the catalog's doors
  has that shape.
