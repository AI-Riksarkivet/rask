---
title: Lakehouse Platform
description: "Index of rask's lakehouse documentation: the catalog, write governance, lineage and authorization."
---

# Lakehouse platform

The lakehouse is the catalog (Lance Namespace REST over Lance tables), the write governance in
its write path (the run rule, labels, a table's data contract), lineage, authorization, maintenance and the events they emit. Compute, ingest and orchestration are the
user's ([ADR 0154](../adr/0154-the-lakehouse-runs-no-ingest-and-no-workflow-engine.md),
[ADR 0155](../adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)). The rulings behind it are the
[decision records](../adr/README.md).

## Design records

The load-bearing records, in reading order:

- [Architecture & Status](../ARCHITECTURE.md) — what exists, what state it is in
- [End-to-End Flow](../FLOW.md) — what happens to a write, in order
- [Data Contract](../DATA-CONTRACT.md) — what it is, how it is enforced
- [Decisions](../adr/README.md) — consolidated architecture decisions
- [Write Governance](../WRITE-GOVERNANCE.md) — the run rule, labels and a table's data contract, in the catalog's write path
- [Lineage](../LINEAGE.md) — the catalog's provenance of each commit, its upstream, downstream and provenance doors, and the commit feed
- [Commit Events](../COMMIT-EVENTS.md) — the published contract of the commit feed, for a pipeline, a lineage tool or a notifier
- [Maintenance Jobs](../MAINTENANCE-JOBS.md) — what a bring-your-own compaction or index job runs, from the due list
- [Authorization](../AUTHZ.md) — who can see and do what in the console
- [DuckDB Access](../DUCKDB.md) — querying governed tables from DuckDB
- [Operators](../OPERATORS.md) — what the platform runs, and rask's own procedures
- [API Surface](../API.md) — the HTTP surface

## Operations

- [Deployment](../architecture/deployment.md) · [Durability](../DURABILITY.md) · [Resilience](../RESILIENCE.md)
- Runbooks: [Production Install](../runbooks/RUNBOOK-prod-install.md) · [On-call](../runbooks/RUNBOOK-oncall.md) · [Backup & Restore](../runbooks/RUNBOOK-restore.md)

## API snapshots (OpenAPI)

The OpenAPI snapshot of the catalog, the one lakehouse service with a public API, checked by `make openapi-check`:

- [`catalog-openapi.json`](../catalog-openapi.json) — the catalog service surface
- [`audit-records.schema.json`](../audit-records.schema.json) — the fields of an audit record, per action, checked by
  `make audit-schema-check`

## Lance format & SDK reference

The vendored upstream Lance documentation (format, SDK, namespace spec) has its own
section: [Lance Reference](../lance/index.md).
