# LH-628 (#879): provenance as rows, and the three lineage doors

Design for the first row of the lineage spec (#878, ADR 0231). Written 2026-11-30 against `main` at `3418267be`.
It follows the rules of #859 and the seam #873 built (`lh624-design.md`).

## What the row must hold

1. Every commit a catalog door announces leaves a record of its run, job, author, table, ref and version, and of each
   input table at its version.
2. A table's upstream, its downstream and the run behind one version are answered at three doors, each judged per table.
3. An erasure finds derived tables from these rows alone, including a table whose commit landed while the catalog died
   before announcing it. That is what the object-store input record (`_table_inputs/`, ADR 0183) guarantees today, by
   being written before the commit. The rows must not weaken it.
4. A declared input is kept for good (owner, 2026-11-30). The spec asked that a commit that did not land leave no
   row; three review rounds each found a way that deleting the record of a commit judged failed also deleted it for a
   commit that had landed (a pass that judged a version it could not record, a pass overlapping another, a commit whose
   inputs were read again by name after a rename), and an erasure was released wrongly each time. The record this
   replaces is never ended either (ADR 0183). So nothing deletes a declaration, and the lineage doors stay exact by
   reading only links a landed commit confirmed.

## Tables (revision 0008)

All in schema `rask`. Uuids are `uuid`; text keys are `COLLATE "C"`. Only the catalog's role holds a grant.

**`provenance`**, one row per announced commit. Written once, never changed.

| Column | Type | Note |
| --- | --- | --- |
| `table_uuid` | uuid | key |
| `ref` | text C | key; `''` is main, else the branch name |
| `incarnation` | text C | key; `''` on main, else the branch identifier, since a recreated branch numbers again |
| `version` | bigint | key |
| `operation` | text | the lineage operation the door announces |
| `author` | text null | the verified caller's principal |
| `run_id`, `job_namespace`, `job` | uuid, text, text, null | all three or none (check) |
| `committed_at` | timestamptz | the commit's own time |
| `event_id` | text null | the owed event's id |
| `inputs` | jsonb | array of `{uuid, version, branch?}`; at most 64 (`run_context.MAX_INPUTS`); check `jsonb_typeof = 'array'` |
| `recorded_at` | timestamptz | default `now()` |

Grant: `SELECT, INSERT`. The spec wrote "one row per commit and input"; the inputs are a JSONB array on the commit's
row instead, because nothing queries inside them (walks read `provenance_links`) and a commit then is one row, read by
its key.

**`provenance_links`**, one row per distinct output table and input table. This is what walks read. Never deleted: a
link is a fact about history once a commit confirmed it.

| Column | Type | Note |
| --- | --- | --- |
| `out_table`, `in_table` | uuid | key `(out_table, in_table)`; index `provenance_links_by_input (in_table, out_table)` |
| `first_declared_at` | timestamptz | the earliest declaration, taken from `provenance_declared` when one stood |
| `last_ref`, `last_incarnation`, `last_version`, `last_committed_at` | null | the newest commit that declared the link; all four or none; null for a clone's link, which no version commit declares |

Grant: `SELECT, INSERT, UPDATE`.

**`provenance_declared`**, each pair of tables a door declared before a commit: the before-the-commit record of ADR
0183, as rows. Written once a pair, never changed, never deleted (revision 0009 gives it this shape).

| Column | Type | Note |
| --- | --- | --- |
| `out_table`, `in_table` | uuid | key `(out_table, in_table)`; index `provenance_declared_by_input (in_table, out_table)`, which erasure's walk reads |
| `declared_at` | timestamptz | default `now()`: the first declaration of the pair |

Grant: `SELECT, INSERT`.

**`provenance_tables`**, where a table named in provenance was last seen: `table_uuid` (key), `location` (null when
unknown), `name` (the canonical id it was last recorded under), `seen_at`. A rename never moves a table's location, so
the location's claim answers its current name at a read. Grant: `SELECT, INSERT, UPDATE`.

## Writes

One seam, `catalog.services.provenance`, holds every statement. No door writes SQL.

**Before the commit (declare).** A door that declared inputs declares them as rows at the moment it files its pending
commit entry (`DoorTable.file_pending_commit`), immediately before that entry and before the commit can land, in a
transaction of its own (`Database.filing()`):

- upsert `provenance_tables` for the output and each input (the request's `Resolver` already holds each uuid and location);
- insert one `provenance_declared` row per input whose link is not yet in `provenance_links`, `ON CONFLICT DO NOTHING`.

A pipeline that runs again declares nothing new, so the steady state is one read. A database that does not answer
refuses the commit 503 code 17, as a failed pending entry does. A refusal before the door reaches its commit (the
judge, authorization, a malformed body) therefore declares nothing.

Nothing deletes a declaration: no door, no commit, no reconcile pass. A commit that fails after declaring leaves its
pair declared, as it leaves an input in the record this replaces; an erasure of that input then names the table as
derived, which is the safe direction. The table holds at most one row a pair of tables.

**With the owed event (commit).** `BaseLineageEmitter` builds a `provenance.Commit` beside the event it builds, from
the same `EmitFields` (table uuid, ref, branch identifier, version, operation, author, run, `InputRef`s, event time),
only when the event names a version and a table uuid. `_send` passes it on, and `OwedPublisher.owe` writes it in the
transaction that writes the event's row, so a commit has both or neither:

1. `INSERT` the `provenance` row, `ON CONFLICT DO NOTHING`;
2. upsert each link, inputs sorted by uuid so two commits never lock links in opposite orders: a new link takes
   `first_declared_at` from the earliest `provenance_declared` row for it, else the commit time; an existing link moves
   its `last_*` only to a newer `last_committed_at`;
3. upsert `provenance_tables`.

`OwedPublisher.direct` (an event sent with no row by design) writes the same in a transaction of its own and logs a
failure. `OwedPublisher.reannounce` (the reconciler) writes it in its `hold` transaction, whatever state the event's row
is in: every statement is idempotent. The reconciler's inputs come from the version's transaction properties, resolved
to uuids by the `ObjectUuids` it already builds for the event.

**A clone's sources** (`table_bases`): the registration's admission upserts the links directly, confirmed, with null
`last_*`, before the clone is admitted, so a registration that dies part-way leaves a link and never an admitted clone
without one.

**The reconciler** writes a commit's provenance when it announces a version its door did not (above), and does nothing
else with these tables.

A commit's link is built from its inputs as its announcement names them, read again by name after the commit. An input
renamed or dropped between the door's judgement and that read is left out of the link, so the lineage doors do not
show it; its declaration, keyed by the uuid the door judged, still names it to an erasure.

Known gap until #880, for the lineage doors only: a commit whose event was published with no row (`no_row`: the
database answered before the commit and failed right after) is on lineage's feed, so today's reconciler does not
announce it again and writes no `provenance` row or link for it. Its declaration stands, so an erasure still finds the
table. `CatalogEventsSentWithoutRow` pages for that case, and #880 makes the reconciler judge by the catalog's own rows.

## Reads

**Upstream and downstream.** A breadth-first walk over `provenance_links`, one query per level: the distinct tables one
step from the current frontier (`out_table = ANY(:frontier)` for upstream, `in_table = ANY(:frontier)` for downstream)
that the walk has not met, limited to what the answer still has room for. It stops at the depth asked, or at 500
tables, and looks one step further only to learn whether more lies beyond. The start table is never in its own answer.
A last query reads the links among the answered tables, each with its newest commit joined by key.

A single recursive query was measured and rejected (2026-11-30, PostgreSQL 16.13, 8,000 tables in 40 layers each reading
50 tables below): its work grows with every reachable table at every depth it is reached at, whatever the answer's
limit: 879.7 ms and 51,406 rows walked to return 501. The level-by-level walk stops when the answer is full.

**Erasure's walk** reads `provenance_links UNION ALL provenance_declared`, downstream, with no depth cap and `UNION` on
the table alone. A superset is the safe direction. The late-derived watch takes a derived table's first declaration
from the earliest of the two.

**Names.** A table's current name is its location's claim's holder while the claim still records its uuid
(`table_claims.names_now`); otherwise the table no longer stands and the answer carries the name it was last recorded
under, with `standing: false`.

## Doors

Under `/management/v1/table/{id}/`, all `GET`, all asking `can_get_metadata` on the named table through the router
(`upstream`, `downstream` and `provenance` join `read_actions.META_READ_ACTIONS`).

- `upstream?depth=` and `downstream?depth=`: depth 1 to 20, default 20. Answer `TableLineage`: the table's name and
  uuid, the direction, the depth walked, `tables` (uuid, name, standing, depth), `links` (output uuid, input uuid,
  first declared, and the newest commit that declared it: ref, version, operation, author, time, run, job, and the
  input's version and branch), and `complete`.
- `provenance?version=&branch=`: answer `VersionProvenance`: operation, author, time, run and job, and each input (uuid,
  name, standing, version, branch). No row for that version: `TableVersionNotFoundError`. A recreated branch answers its
  newest incarnation.

Every table in an answer other than the named one is judged on its own uuid in one batch (`Authorization.batch_check`,
`can_get_metadata`), as `erasure._hidden_derived` does, before any name is resolved: names are read only for the tables
the caller is shown, a bounded number at a time. A table the caller may not see is left out with every link that
touches it, and `complete` is false. `complete` is also false when the walk stopped at the depth asked with more beyond,
or at 500 tables. With authorization off every table is shown.

## What goes

- `catalog.services.table_inputs`, the `_table_inputs` prefix (`control_prefixes`, the chart's store-policy list, the
  two runbooks), and its two path assertions in the vend tests.
- `catalog.services.erasure_derived`'s reads of the input record and of `lance_catalog$provenance$edges`.
- `lakehouse.derived_tables`, with its other caller: lineage's `GET /tables/{name}/derived` and
  `ProvenanceStore.derived`. The downstream door replaces it. `scripts/governance_demo.py` and
  `tests/e2e-py/test_governance_e2e.py` move to the catalog's door.
- No record is migrated: the estate is pre-production (ADR 0231).

## Changes, in order

Each is built with failing tests first, reviewed, deployed and read back before the next starts.

1. **Rows and doors.** Revision 0008, the seam, the declare at each door, the write with the owed event, the reconciler's
   write, the clone's links, the three doors, the OpenAPI document and the
   console's generated types. The input record is still written and still what erasure reads.
2. **Erasure reads the rows; the old record goes.** Revision 0009 gives `provenance_declared` its lasting shape;
   `erasure_derived` reads the seam; everything under "What goes" is
   deleted; the skill, `CONTEXT.md` and the operator documents are made true.

## Tests

One seam: the catalog's doors over HTTP on a real Postgres, a real OpenFGA and moto, with the real `BusEmitter` on a
`BusDouble`. Provenance is asserted through the three doors and through an erasure's verification, never by selecting
rows. One test per acceptance clause, replacing the test of the same seam:

| Clause | Test |
| --- | --- |
| upstream, downstream, version provenance | one flow: a table written from two inputs, read at all three doors |
| hidden table, `complete: false` | two readers with different grants |
| rename keeps the chain | rename an input, read both doors |
| depth cap | a chain longer than the depth asked |
| branch commits | a declared commit on a branch |
| a commit that failed after declaring | it confirms no link, so no lineage door names it (change 1), and its declaration still holds an erasure of the input (change 2) |
| erasure held until followed; found at once; late derived | `test_an_erasure_finds_every_table_derived_from_a_source.py`, rewritten on the catalog alone |
| a door that died after its commit | the commit lands, the announcement is stopped, an erasure still names the table |

## The four facts

GitOps: a migration in the release's Job, nothing live-only. Cloud native: the platform's Postgres, no new workload.
Lance-namespace/table-idiomatic: the run and inputs still ride the commit's transaction properties
(`lance_docs/PROVENANCE.md` § Transaction properties); the rows are the catalog's index of them. Zero trust: only the
catalog's role reads or writes the tables, each with the least it needs, and every answer is judged per table at the read.
