# 0231. The catalog keeps provenance, and the lakehouse runs no lineage service (2026-11-29)

**Status:** accepted. Amends [ADR 0230](0230-the-catalogs-governance-records-live-in-postgres.md) §5 (provenance is rows of the
catalog's database).

## Context

A catalog commit already carries its run, job, author and inputs ([ADR 0156](0156-the-audit-grilling-amends-0155.md),
[ADR 0191](0191-a-rename-is-one-renamed-dataset-and-a-commit-names-its-writers-run-as-parent.md)), the run rule is judged in the
catalog, and erasure relies on the catalog's own record of each writing table's declared inputs
([ADR 0183](0183-an-erasure-names-every-table-a-run-declared-it-read-whatever-lineage-has-recorded.md)). A lineage service beside it
would keep a second record of the same links, filled only once it consumes the catalog's announcement, so it can lag. It would also
need an intake for claims from outside, with an authorization of its own, which nothing in the lakehouse posts to.

Lance engines report no lineage of their own, as Iceberg engines do through their OpenLineage integrations, and rask's erasure needs
the record.

## Decision

1. **The catalog is the one record of provenance.** For every commit it announces it keeps the run, job and author, the table, ref
   and version written, and each input table at its version, as rows in its own Postgres database, written in one transaction with
   the event the commit owes. The inputs a write declares are recorded before its commit lands, so an erasure finds a commit the
   catalog had not yet announced.
2. **The catalog answers lineage.** Doors answer a table's upstream, its downstream and the run behind a version, from those rows. A
   table the reader may not see is left out and the answer says it is incomplete.
3. **The commit feed is a catalog door.** It reads the commit topic's stream by sequence, as the control events poll does
   ([ADR 0216](0216-the-events-poll-reads-the-control-stream.md)), and judges each event per table at the read. The stream's
   retention is the feed's.
4. **The lakehouse runs no lineage service, no intake for lineage claims and no forwarder.** A lineage tool is a client's: its engines
   report to it, and it reads the commit feed with an account of its own. The lakehouse holds no credential to it.
5. **Erasure and the commit reconciler read provenance from the catalog's own rows.** None of it is in a Lance table.
6. **The run rule stays the means of completeness.** Where it is on, a write that adds data names its run and inputs or is refused.

## Consequences

- A link to a dataset outside the lakehouse is not recorded. A table is derived only when a commit declared its input.
- A writer can still leave out an input it read. The catalog checks that each named input is one the writer may read, and cannot see
  one it did not name.
- The catalog serves the feed and the lineage reads as well as the write path, so those reads must scale apart from it. The feed
  bounds how many pages a replica serves at once and answers 429 past them.
- A lineage read asks the rung a describe asks, `can_get_metadata`, and no rung of its own. A table's history door already shows each
  commit's author to the same readers, and every other table in an answer is judged on its own.
- The estate's event-feed account (`event_reader`, `can_read_event_feed` on the estate root) is served whole events, every output's
  schema facet and storage location among them. Granting `event_reader` discloses every table's schema and location on the estate.
- A declared input is kept for good. No commit, door or reconcile pass deletes one, since none can tell every commit that failed from
  one that landed with its answer lost.

## Considered options

- **Apache AGE in Postgres.** Cypher has no unique constraints and AGE's `MERGE` duplicates nodes under concurrent writers. Its
  variable-length match enumerates paths, and lineage has one path per run between the same two tables. A walk over table-to-table
  rows is a recursive query on ordinary tables.
- **A full OpenLineage backend inside rask** (jobs, column lineage, search). The catalog does not hold column or job detail, only an
  engine does, so it means an intake of claims.
- **A lineage service with its own intake, feed and edge list.** It keeps two records of the links, and each of its parts is a copy or
  a lineage tool's job.
- **A forwarder to the client's lineage tool.** The lakehouse would deliver into a client's system with a credential it must hold. It
  publishes, and a client reads.
