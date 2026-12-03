# 0231. The catalog keeps provenance, and the lakehouse runs no lineage service (2026-11-29)

**Status:** accepted. Source: the owner's `/grill-with-docs` of 2026-11-29, which began from "it should live in
pg-graph" and ended, after an audit of every part of the lineage service and a reading of Lakekeeper, Gravitino and
Polaris from source, on the owner's "lets spec, to ticket and ship". Supersedes ADR 0158 in whole; amends ADR 0230 §5
("Provenance stays as it is") and the story of #859 that lineage holds no database credential, which holds trivially
once there is no lineage service.

## Context

ADR 0158 kept a lineage service: an intake for OpenLineage events from the catalog and from pipelines, a feed and an
edge list as Lance tables in the catalog's provenance namespace, and a forwarder to a bring-your-own graph backend.
Three things were found on 2026-11-29.

- **The catalog already keeps the record erasure relies on.** Lineage's edge list is filled only once lineage consumes
  the catalog's announcement, so the catalog writes its own record of each writing table's declared inputs before the
  commit lands (ADR 0183) and erasure walks both. Two records of one fact, one of which can lag.
- **Nothing in the lakehouse's production code posts to the intake.** A catalog commit already carries its run, job,
  author and inputs (ADR 0156, ADR 0191), and the run rule is judged in the catalog. The intake exists for claims from
  outside, and its authorization, run-author binding and parked deliveries exist only because of it.
- **No door answers what a table was built from.** The one lineage read is downstream only, and a graph backend outside
  the lakehouse does not hold its permissions.

Lakekeeper emits a CloudEvent per change to a table, view or generic table (no other change reaches a broker) and stores
no lineage; Gravitino takes OpenLineage and passes it on; Polaris
has an intake that stores nothing. None has issued a decision against a catalog keeping provenance: it has not been in
their scope, since Iceberg engines report lineage through their own OpenLineage integrations. Lance engines have none,
and rask's erasure needs the record.

## Decision

1. **The catalog is the one record of provenance.** For every commit it keeps the run, job and author, the table, ref
   and version written, and each input table at its version, as rows in its own Postgres database (ADR 0230), written
   with the event the commit owes. The record in `_table_inputs/` and lineage's `edges`, `runs` and `events` tables go.
2. **The catalog answers lineage.** Doors answer a table's upstream, its downstream and the run behind a version, from
   those rows. A table the reader may not see is left out and the answer says it is incomplete, as the derived-tables
   door answers today.
3. **The commit feed is a catalog door.** It reads the commit topic's stream by sequence, as the control events poll
   does (ADR 0216), and judges each event per table at the read. The stream's retention is the feed's.
4. **The lakehouse runs no lineage service, no intake for lineage claims and no forwarder.** A lineage tool is a
   client's: its engines report to it, and it reads the commit feed with an account of its own. The lakehouse holds no
   credential to it. The Marquez fixture, the provenance namespace and lineage's doors go.
5. **Erasure and commit reconcile read the catalog's own rows.** Nothing in the catalog reads a Lance table to decide.
6. **The run rule stays the means of completeness.** Where it is on, a write that adds data names its run and inputs
   or is refused.

## Considered options

- **Apache AGE in Postgres (pg-graph).** Cypher has no unique constraints and AGE's `MERGE` duplicates nodes under
  concurrent writers; its variable-length match enumerates paths, and lineage has one path per run between the same two
  tables. A walk over table-to-table rows is a recursive query on ordinary tables, as Marquez's is.
- **A full OpenLineage backend inside rask** (jobs, column lineage, search). The catalog does not hold column or job
  detail, only an engine does; taking it means an intake of claims, which is what is being removed.
- **Keep ADR 0158.** Keeps two records of the links, a service whose every part is a copy or a lineage tool's job, and
  no upstream answer.
- **Keep the forwarder** (Gravitino keeps one). It is the lakehouse delivering into a client's system with a
  credential it must hold; the lakehouse publishes and a client reads, as with notifiers (ADR 0190).

## Consequences

- One service, one Deployment, five Lance tables, an intake and an outbound credential fewer. The lakehouse is the
  catalog and maintenance.
- A link to a dataset outside the lakehouse is no longer recorded: a table is derived only when a commit declared its
  input, which is the glossary's definition.
- A writer can still leave out an input it read. The catalog checks that each named input is one the writer may read,
  and cannot see one it did not name.
- The catalog serves the feed and the lineage reads as well as the write path, so those reads must scale apart from it.
- Clients that read the feed (the workbench, any pipeline) move to the catalog's door in the same change that removes
  lineage's.
- A lineage read asks the rung a describe asks, `can_get_metadata`, and no rung of its own (owner, 2026-11-30): a table's
  history door already shows each commit's author to the same readers, so a second rung would hide nothing they cannot
  see, and every table in an answer is still judged on its own.
- The estate's event-feed account (`event_reader`, `can_read_event_feed` on the estate root) is served whole events at
  the commit feed, every output's schema facet and storage location among them, where lineage's projection served it a
  cut: granting `event_reader` discloses every table's schema and location on the estate (LH-629, 2026-12-01).
- A declared input is kept for good (owner, 2026-11-30; `docs/research/postgres-move/lh628-design.md`): no commit,
  door or reconcile pass deletes one, as nothing ended the record of ADR 0183.
- Maintenance's run reports are sent once (owner, 2026-12-03; `docs/research/postgres-move/lh630-design.md`, amending
  ADR 0230 §7 for these events alone): a report the bus does not take is lost and counted, and the object-store outbox
  that only the lineage service drained is deleted. Nothing in the lakehouse reads those reports; the catalog's commit
  and governance events stay rows it owes.
- The commit feed bounds its own share of a replica (LH-630, 2026-12-01): a limit on concurrent pages answering 429,
  one batched stream read a page and one signature check an event a replica, after eight followers paging 500 events
  each were measured slowing a commit by 60% (`docs/research/postgres-move/lh629-built-vs-references.md`).

**The four facts.** GitOps: one release object fewer and no state outside the catalog's database and the bus. Cloud
native: the lineage tool is a named outside service, never bundled. Lance-namespace/table-idiomatic: the run and inputs
ride the commit's own transaction properties. Zero trust: no intake of unverifiable claims, no outbound credential, and
every lineage answer judged per table.
