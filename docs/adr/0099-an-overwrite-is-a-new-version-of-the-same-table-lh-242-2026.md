# 0099. An Overwrite is a new version of the same table (LH-242, 2026-10-05)

**Status:** accepted, amended by [ADR 0221](0221-protection-guards-a-tables-drop-not-its-rows.md) (an Overwrite asks nothing
of deletion protection) and by [ADR 0212](0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md)
(the platform names no provenance column).

**Problem.** The spec gives `CreateTable` an Overwrite mode ("the existing table is dropped and a new table with this name
is created") and `InsertIntoTable` one ("remove all data in the table and then insert data to it"). Lance records both as
one more version of the same dataset, whose earlier versions stay readable. Treating an Overwrite as half a drop resets
who may read a history that is still there.

**Decision.** The history is kept, so the table continues whole. Its uuid, its grants and its owner stay, and the caller is
not made owner.

**Which right each door asks.** `insert?mode=overwrite` asks the writer rung (`can_write_data`): it keeps the table's own
schema, so it does what a delete of every row followed by an insert does. `create?mode=Overwrite` over an existing table,
and an `Overwrite` at `version/create`, ask `can_drop`, because they may replace the schema too. Lakekeeper and Polaris
put an in-place replace at their writer tier and keep the drop tier for a replace that ends the table's identity.

**What a create Overwrite may change.** Every column is the payload's to add, drop or re-type, except the table's primary
key and the ancestors of a nested key. The payload must carry those at the table's type, or it is refused 400. Schema
metadata under `lineage.*` and `rask.*` stays the table's. The schema it replaces is the one the request read: one another
writer changed meanwhile answers 409 code 14, since Lance would commit the Overwrite over the change with nobody told
(`lance_docs/lance/format/table/transaction.md` § Overwrite Compatibility), and the caller describes the table and sends it again.

**What it announces.** An Overwrite is announced as the write it is, the `overwrite_table` run event with the `OVERWRITE`
lifecycle state, and emits no control event on any door. The control topic says that a governed object came into being,
went, moved or changed who may act on it, and an Overwrite does none of those. A create in Overwrite mode that finds no
table does announce `table_created`. Lakekeeper and Polaris draw the line in the same place.

**Alternative.** A real drop to the trash plus a fresh location. Every Overwrite would then change the table's location, for
a mode whose Lance form already keeps the history.
