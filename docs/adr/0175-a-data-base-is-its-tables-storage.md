# 0175. A data base is its tables' storage: reached under the catalog's own identity, and reclaimed by maintenance (2026-10-24)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): base records and
data directories are rows.

## Context

A table may spread its fragments across approved data bases (`catalog.multibase.dataBases`), each table in its own
directory beneath a base. Lance lets a base carry credentials of its own (`base_<id>.<key>` options,
`lance_docs/lance/guide/object_store.md`), and its cleanup is root-scoped: measured on pylance 13.0.0,
`cleanup_old_versions` after an overwrite removes every superseded version and none of a base's files.

## Decision

- **A data base on the estate's store is its tables' storage, reached under the catalog's own identity**, as a table's root
  is. No base carries a credential of its own. A vend's one session grants the table's own directory in each base,
  read-only at every tier, plus delete at the maintain tier.
- **A base on another store or account is out of scope.**
- **Maintenance reclaims each table's data directories.** The expiry pass lists each directory the table's base record
  names as its own, subtracts every file a retained version of main or of any branch references, and deletes the rest once
  it is older than Lance's unverified-file age, 7 days. A reclaim is audited and announced.
- **A deleted row's bytes on a base are reported, not rewritten.** pylance's `CompactionOptions` has no target base, so a
  rewrite would move the table's rows into its root, and the compaction gate refuses such a table.
- **Every path that ends a table with its bytes deletes its data directories before the record that names them goes.** One
  rule chooses the directories (`lakehouse.records.data_directories`): a plain base whose claim names the table. Any other
  directory is left to whoever's bytes it holds, and logged. A directory a live dataset reads through refuses the delete,
  as a root does.

## Consequences

- The store must grant the catalog's and maintenance's identities on every data base's bucket.
- A writer that stages fragments on a base and commits more than 7 days later loses them, as Lance's own reclaim of `data/`
  would have it.
- An erasure keeps naming a deleted subject's bytes on a base until a compaction can rewrite them there.
