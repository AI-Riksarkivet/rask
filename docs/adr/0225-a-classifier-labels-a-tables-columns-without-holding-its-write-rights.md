# 0225. A classifier labels a table's columns without holding its write rights (2026-11-21)

**Status:** accepted. Owner: "Classify without write rights".

## Context

A column's classification is field metadata under the platform prefix (`rask.classification`), written through
`update_field_metadata`. The model has a `classifier` rung (`can_classify`) on the table, and `can_apply` on each
`classification:<value>`, so that a person can classify without holding data or DDL rights. A door that asks `can_write_data` first
defeats that separation of duties.

## Decision

The rung of `update_field_metadata` is decided by what its body changes.

- **A body that changes governance keys and nothing else** (every update names at least one key, every key is under `rask.`, and no
  update sets `replace`) asks `can_classify` on the table in place of `can_write_data`, and `can_apply` on each value it sets.
- **A body that changes any ordinary key**, or replaces a field's metadata, asks `can_write_data`, and `can_classify` and
  `can_apply` as well when it touches the governance namespace.
- **A body the router cannot read as one of these** keeps the writer's rung.

The caller is authenticated from its headers before the body is read, and the read-only window and the run rule apply to a
classification as to any write.

## Consequences

- A classifier labels and clears labels on any branch, and reads and writes no row. A writer who is not a classifier is refused
  every governance key.
- A classifier may clear any governance key without a grant on its value. Clearing `rask.classification=restricted` makes the table
  vendable as raw bytes again, to the readers it already has.
- Every classification commits a version, so a classifier adds versions to the table and contends with its writers.
- A label pins its column: alter and drop are refused until an owner or a classifier clears it.
- Naming a missing path answers a caller without `can_get_metadata` with only the paths it sent, not Lance's list of fields. Such a
  caller can still test column names one at a time, and learns which branches exist and the table's current version. Seeing without
  reading is a rung of its own, `describer`
  ([ADR 0227](0227-a-describer-sees-without-reading-and-a-modifier-runs-the-lifecycle-without-granting.md)).
