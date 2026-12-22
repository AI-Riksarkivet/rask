# 0221. Protection guards a table's drop, not its rows (2026-11-20)

**Status:** accepted. Supersedes the protection clause of ADR 0099; the rest of that record stands.

## Context

An overwrite, a delete whose predicate matches every row and a merge that deletes what its source does not name each empty a table.
Whether a predicate matches every row is not something the catalog can judge without running it. A guard on `delete` would either
refuse every delete on a protected table or be passed by `id >= 0`, and a guard the next spelling passes is not a guard.

## Decision

**Protection guards what ends a table:** its drop, its deregister, its rename away and the cascade of a namespace that holds it. It
guards no write of the table's rows. A protected table takes an overwrite, a delete and a merge like any other table, each judged by
the caller's rung, the run rule and the table's data contract. An overwrite through the create door, and a stock client's at
`version/create`, asks `can_drop`, since it replaces the schema as well as the rows.

- **Lance-idiomatic.** Each of those writes commits one more version of the same dataset. Every earlier version stays readable until
  version expiry removes it, and a restore brings one back. A drop ends the table, which is what protection exists to stop.
- **Zero trust.** A rule that one spelling of an operation meets and another passes reads stronger than it is. What a caller may do
  to a table's rows is stated where every spelling is judged: the grant.

## Consequences

- A project that wants a table's rows held against a writer withholds the writer's grant. Keeping earlier versions readable for
  longer is the table's maintenance policy.
