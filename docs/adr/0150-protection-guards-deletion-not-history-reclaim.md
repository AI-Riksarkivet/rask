# 0150. Protection guards deletion, not history reclaim (2026-10-10)

**Status:** accepted. [ADR 0221](0221-protection-guards-a-tables-drop-not-its-rows.md) applies the same rule to a table's
rows.

## Context

Lance separates retention from cleanup. A version that must survive is tagged, and branches keep their referenced files
the same way (`lance_docs/lance/guide/tags_and_branches.md`). Deleting a tag or a branch is what makes its versions
reclaimable, so it is history reclaim and not the deletion of a table.

## Decision

- Deletion protection guards dropping a table, namespace or warehouse. It does not guard history reclaim.
- `version/delete`, tag delete and branch delete read no protection record and take no `force`. Authorization alone
  governs them.
- A version that must be retained is retained the Lance way, with a tag.

## Consequences

- Protected tables are compacted and cleaned on the normal cadence, and they do not grow without bound.
- An erasure can release a tag or branch pinning erased data on a protected table
  ([ADR 0138](0138-an-erasure-rebases-a-pinning-branch-after-a-seven-day-notice.md)).
