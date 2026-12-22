# 0155. Write governance is in the catalog's write path; the lakehouse runs no stage, no training and no engine (2026-10-12)

**Status:** accepted, amended by [ADR 0211](0211-labels-a-project-defines-replace-tiers-and-the-run-rule-stands-alone.md)
(no tiers: the run guarantee is a namespace property and a layering is a project's labels) and
[ADR 0212](0212-publication-goes-and-a-tables-data-contract-is-checked-on-every-commit.md) (no gate and no promotion: a
table's data contract is checked on every commit). The catalog serves no model registry.

## Context

Moving rows from one table to the next, training a model and compacting a table are the user's pipeline. Four things
around them are governance: who may write, the record of what a write came from, the rules a write must meet, and the
announcement that it happened. Run by a pipeline service, those four bind only the writers that go through it.

Lakekeeper runs no pipeline: its background work is expiry, purge and log cleanup, and its own medallion example writes
every layer from an external job.

## Decision

- **Write governance is enforced in the catalog's write path**, so no writer can bypass it. The catalog judges the
  caller's rung, the run rule and the data contract on every commit, and announces every committed write itself.
- **Moving data between tables is the user's pipeline**, on their compute and orchestrator. The lakehouse runs no stage,
  no training and no engine, and names none.
- **Maintenance decides, it does not rewrite.** Version expiry, trash purge, the orphan check, the cross-store reconcile
  and protection stay, with the policy of what needs compacting or reindexing. The rewrites are a bring-your-own job's
  ([ADR 0162](0162-the-lakehouse-builds-nothing-maintenance-decides.md)).

## Consequences

- A lakehouse with no engine is the only shape.
- What a pipeline's run did beyond the commits it made is the pipeline's to report; the lakehouse emits nothing for work
  it does not run.
