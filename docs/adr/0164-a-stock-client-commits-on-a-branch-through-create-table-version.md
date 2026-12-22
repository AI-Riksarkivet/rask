# 0164. A stock client commits on a branch through `CreateTableVersion`; `CreateTableBranch` creates it (2026-10-15)

**Status:** accepted.

## Context

The spec puts `branch` on `CreateTableVersion`, `ListTableVersions` and `DescribeTable`, and defines `CreateTableBranch`
(`lance_docs/ns_catalog/spec.yaml`). A branch is a shallow clone inside its table, keeping its own version history and
files under `tree/<name>/` (`lance_docs/lance/format/table/branch_tag.md`). Measured on pylance 13.0.0:

- A stock client opens a branch with the table's own `DescribeTable`, never sending `branch`, and then stages under
  `tree/<branch>/` on the credential that describe vended.
- Lance's own `create_branch` commits a shallow clone and then writes `_refs/branches/<name>.json` itself. With the commit
  refused, no ref is written.
- Lance reads every name under `_refs/` ending in `.json` as a ref, so one planted object fails every tag listing.

## Decision

1. **`CreateTableBranch` creates a branch.** The spec door writes the branch's first version and its ref. A stock client's
   own `create_branch` is refused 404 (code 22) naming that door, with nothing committed.
2. **Every later commit on a branch goes through `CreateTableVersion` with `branch`, judged like main's.** The judge opens
   the staged version at the branch's own location against the branch version it follows and applies every rule main's
   commits meet. The rungs are the table's, since the model has no branch object, and the event names the branch.
3. **The compaction gate weighs only bases outside the table.** A branch reads its parent through a base on the table's
   root, which is the table's own history.
4. **The table's write credential reaches every branch.** The write tier adds put on `<table>/tree/*` and denies final
   manifest names at any depth. `_refs/` and `_mem_wal/` stay ungranted. A branch-scoped vend keeps its own branch's
   directories only.

## Considered options

- **Serve Lance's own `create_branch`** by judging its clone. The client then writes the ref itself, which needs a writer
  grant under `_refs/`. A session policy cannot refuse a put over an existing key, so a writer could rewrite a branch's
  parent version, which cleanup's pins read, or fail every ref listing.
- **Judge the clone and have the catalog write the ref.** The client's own put of the ref then fails, so `create_branch`
  raises although the branch exists.
- **Grant the branch directories only once a table has a branch.** A credential vended before a branch existed could not
  stage on it.
- **Keep the table's credential on main.** A stock client could not stage on a branch at all.
- **Vend per branch through `DescribeTable.branch`.** No client sends the field.

## Consequences

- A pylance user creates a branch with `create_table_branch` on the namespace and then writes it as usual.
- A writer of a table may stage on every branch of it, and every such commit is judged.
- The wider policy leaves less room under the 2,048-byte session-policy limit: at a 63-character bucket name the longest
  table prefix a write credential fits drops from 109 to 89 characters. The owner chose this cost.
