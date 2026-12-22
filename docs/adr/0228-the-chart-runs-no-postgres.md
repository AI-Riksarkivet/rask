# 0228. The chart runs no Postgres (2026-11-23)

**Status:** accepted, amended by [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md): the catalog has a database of
its own, so the chart always names the platform's Postgres. It supersedes ADR 0125 and the Postgres half of "the lakehouse's own
stores are optional subcharts" in [ADR 0153](0153-the-app-chart-is-the-product.md), and withdraws ADR 0033's `pg_dump` fallback.

## Context

A Postgres is a platform service: the platform team runs it, makes it highly available and backs it up. A copy bundled in the
product chart brings an operator, a CRD bundle, an extension image and a backup job with it, and makes each of them rask's to
maintain. Owner: "The database is managed by the plattform team".

## Decision

1. **The product chart renders no Postgres, no database backup and no CloudNativePG object.**
2. **The chart names the platform's Postgres** by `postgres.externalHost`. `postgres.enabled` says the estate uses the development
   fixture.
3. **Development and CI get a stock Postgres from a fixture**, `deploy/fixtures/postgres`: one server on one volume, with no backup.
   A real deployment is refused it, as it is refused the other development stand-ins.
4. **rask documents the restore and proves it; the platform runs the backups.** The catalog's database, OpenFGA's and the object
   store are restored to one point, by `docs/runbooks/RUNBOOK-restore.md`. All are taken inside the read-only window, once every
   credential vended before it has expired, so any instant of the window is the same state. A store taken at another time is a
   degraded restore, and the runbook says so. `make backup-restore` runs the procedure's logical form against an estate made through
   the catalog's doors, and fails on any record that did not come back as it was. No backup runs in the release.
5. **rask has no CloudNativePG prerequisite.**

## Consequences

- A deployment on a platform Postgres whose backups are poor has no second copy from rask.
- A point-in-time restore of the server and a store snapshot are in the runbook and are not drilled.
- The development Postgres is not durable. Losing its volume loses the grants made at the doors; the catalog converges the declared
  ones again.

## Considered options

- **An optional bundled Postgres subchart, called not production ready:** a second way to run what the platform already runs. rask
  packages its database as it does its secret store, object store, bus and identity provider.
