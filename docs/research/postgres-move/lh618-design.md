# LH-618 (#867): protection and trash are one row per governed object

The design #867 is built to. It follows ADR 0230 (decision 1 names protection and trash "columns of one row a governed
object"; decisions 6, 7 and 10 set the order of steps; decision 13: nothing is migrated). `lance_docs/` is silent on
both kinds: Lance defines no protection and no trash (`lance-docs-study.md` §8). The one Lance fact the design stands on
is that a table's name is its `__manifest` row, which a drop removes with `DeregisterTable` and an undrop restores with
`RegisterTable` (`lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md`). The catalog cannot change that row
in a database transaction, so every change of a name is a row change plus a `__manifest` call, put in order by a step
the row says is owed. Lakekeeper is read only as the reference (`lakekeeper-postgres-study.md`); every choice below is
justified from the ADR and the measured behaviour of rask's own code.

## What moves, and where the row stops

| Kind | Today | After #867 |
| --- | --- | --- |
| Table and namespace protection | `_protection/<kind>/<uuid>` JSON (`lakehouse.records.protection`) | the row's `protected`, `protected_by` |
| Table and namespace trash | `_trash/<kind>/<uuid>` JSON (`lakehouse.records.trash`) | the row's trash columns |
| Branch trash | `_branch_trash/` | unchanged: #868 |
| Location claims, base records, the drop's fence | `_locations/`, `_bases/` | unchanged: #869 moves them, and makes create, register, undrop and rename owed steps too |
| Clone endings | object store | unchanged: #870 |
| Warehouse and project protection | already rows (`rask.warehouses`, `rask.projects`) | unchanged |

Maintenance's reads of the trash move to the row in the same change (no dual path): maintenance gets `SELECT` on the
table. Its other reads and the sweep cutoff are #874's.

## The row: `rask.governed_objects`

One row a table or namespace that has protection or trash state, keyed by the uuid the catalog minted (ADR 0173). A row
is created by the first change that needs one (an arm of protection, a drop, a cascade's lock) and deleted when its
object ends (a deregister, a destroying drop's end, the trash's end, a warehouse's delete). A table or namespace with no
row is live and unprotected, which is also what every object made before the deploy reads as (decision 13). No row
holds a name the object is reached by: names stay in `__manifest` (decision 2). `dropped_as` is the name a trashed object
held when it was dropped, a fact of the trash, which an undrop addressed by name finds it by; a live object's row has
none, and a name column can join the row later without touching it.

```sql
CREATE TABLE rask.governed_objects (
  object_uuid   uuid PRIMARY KEY,
  kind          text NOT NULL CHECK (kind IN ('table', 'namespace')),
  -- change 1: protection
  protected     boolean NOT NULL DEFAULT false,
  protected_by  text,
  CHECK (protected = (protected_by IS NOT NULL)),  -- an armed protection names who armed it
  -- change 2: the trash
  dropped_at    timestamptz,          -- the drop committed: the object is in the trash
  deadline      timestamptz,          -- stamped at the drop: no later change of the grace period shortens it
  dropped_by    text,
  dropped_as    text COLLATE "C",     -- the canonical name it was dropped under
  location      text,                 -- a table's bytes; none for a namespace or a declared-only table
  namespace_uuid uuid,                -- the namespace it was dropped from
  cascade       uuid,                 -- the namespace whose recoverable cascade dropped it
  properties    jsonb,                -- a namespace's properties: their only copy once its __manifest row is gone
  residue       boolean NOT NULL DEFAULT false,  -- bytes to delete, never to restore (change 3)
  drop_id       text,                 -- the drop's id: its announcements' evidence and its keyed resend
  owed_by       text,                 -- a __manifest step this row's change requires began under this request
  owed_since    timestamptz,          --   ... at this time, and is not confirmed
  released_at   timestamptz,          -- its grants were revoked past the deadline
  refusals      integer NOT NULL DEFAULT 0,
  refused_at    timestamptz,
  refusal       text,
  CHECK ((dropped_at IS NULL) = (deadline IS NULL)),
  CHECK (dropped_at IS NOT NULL OR (released_at IS NULL AND refusals = 0 AND NOT residue)),
  CHECK (dropped_at IS NULL OR NOT protected),       -- a drop ends the protection it overrode or found off
  CHECK ((owed_by IS NULL) = (owed_since IS NULL))
);
```

Indexes, each predicate equal to its readers' filter:

- `governed_objects_trash_by_name (kind, dropped_as, object_uuid) WHERE dropped_at IS NOT NULL`: an undrop and a tasks door
  by name, and the warehouse's trash listing by its id's prefix, paged by `(dropped_as, object_uuid)` (the listing key today).
- `governed_objects_trash_by_cascade (cascade) WHERE cascade IS NOT NULL`: a namespace undrop's subtree.
- `governed_objects_release_due (refusals, deadline, object_uuid) WHERE dropped_at IS NOT NULL AND released_at IS NULL`: the
  release backstop, least refused first (AC4).
- `governed_objects_purge_due (refusals, deadline, object_uuid) WHERE released_at IS NOT NULL`: the purge, least refused first.
- `governed_objects_owed (owed_since) WHERE owed_by IS NOT NULL`: the catalog's sweep of owed steps.

Grants: the catalog `SELECT, INSERT, UPDATE, DELETE`; maintenance `SELECT` (change 2). Every deadline is judged on the
database's clock (`clock_timestamp()` in the statement that decides), so every replica and maintenance judge one clock.

## Change 1: protection is the row

- Revision 0011 creates the table with its protection columns. `catalog.core.rows.GovernedObjectRow` holds the row while
  the catalog alone reads it (ADR 0224); change 2 moves it to `lakehouse.records.governed_objects` once maintenance reads
  it, as `warehouse_records` holds the warehouse's. The catalog's reads and writes are `catalog.services.protections`.
- Arming is `INSERT … ON CONFLICT (object_uuid) DO UPDATE SET protected = true, protected_by = excluded.protected_by` (the latest armer, whom the read door answers), clearing an
  `UPDATE`. Both protection doors owe their control event in the same transaction (ADR 0230 §7, kind 1), as the
  warehouse door does, and answer what they answer today.
- The guards (`hierarchy.require_table_unprotected`, `…_namespace_…`, `…_descendants_…`) read the row; a cascade reads
  its descendants in one query, not one GET each, with the uuids bound as one array (`object_uuid = ANY(:uuids)`): a
  list bound one parameter per uuid is refused past the 65,535 parameters a statement carries (measured 2026-12-04 on the
  fixture's Postgres 16.13 through psycopg). On 200,000 rows the custom plan scans for 65,536 uuids in 62 ms and probes the
  primary key for 10 in 0.06 ms, and the generic plan a prepared statement falls back to probes the key for both (45 ms
  for 65,536).
- A recoverable drop clears the row's protection; an object's end deletes its row (`object_endings`).
- Deleted: `lakehouse.records.protection`, `catalog.services.protections`' store read, the `_protection/` prefix and its
  place in `object_records`, and the record-level tests (a column cannot be "unreadable").
- Read back live: arm a scratch table, its drop refused 409 (code 19), clear it, drop it.

## Change 2: the trash is the row

Revision 0012 adds the trash columns to `rask.governed_objects`, with `owed_step` (`drop`, `undrop` or `release`) beside
`owed_by` and `owed_since`, the checks above, the five partial indexes, and `SELECT` for maintenance. The row model is
`lakehouse.records.governed_objects.GovernedObjectRow`; the reads are `lakehouse.records.trash` (`get`, `named`,
`under`, `of_cascade`, `keeps`, `kept_among`, `every`, `due_for_release`, `due_for_purge`), each carrying the database's
clock as `TrashRecord.read_at`; every change is the catalog's, in `catalog.services.trashing`. No transaction is held
across a `__manifest` call or an OpenFGA write (ADR 0230 §10): each step outside the database is claimed on the row in
one statement whose condition is the whole judgement, taken, and confirmed in a second statement. While a step is owed
no other request acts on the object. Nothing is migrated: a `_trash/` object left on a control root is read by nothing,
and the catalog's and maintenance's store policies grant no `_trash/*`.

### Drop (AC1, AC3)

**The mark is the drop.** For a recoverable drop:

1. Fence the location's claim under the drop's id.
2. **One transaction**: `trashing.mark_dropped`, an `INSERT … ON CONFLICT (object_uuid) DO UPDATE … WHERE dropped_at IS
   NULL [AND NOT protected unless force] RETURNING object_uuid`, writes the trash columns, ends the protection it
   overrode, and owes the detach on the row (`owed_step = 'drop'`, `owed_by` the drop's id, `owed_since` the
   statement's time; the deadline is that time plus the grace exactly). The drop's announcement is owed in the same
   transaction. No row back: `trashing.refused_as` reads why, and the drop answers the protected table's 409 (code 19)
   or the table that changed 409 (code 14), nothing changed. This statement is the drop's commit point.
3. `DeregisterTable` under the fence.
4. `trashing.confirm_drops` clears the owed step where this drop still owes it; the fence is lifted.

A drop is completed, never undone. A request that fails after its mark hands its step to the catalog at once
(`trashing.leave_to_the_catalog` moves `owed_since` before any lease) and answers an error for a drop that will finish.
A request that stops leaves the step owed, and the catalog's timer `catalog-owed-steps` (`catalog.api.owed_steps.tick`,
always on, every `LANCE_OWED_STEPS_PERIOD_SECONDS`, default 30 s) settles each step owed for longer than the lease
(`location_claims.LEASE`, 15 min), at most 200 a tick, the longest owed first: a table still registered under the uuid
(at the name it was dropped as, or the name its location's claim holds it under) is deregistered, a namespace still
standing is dropped (one still holding something stays owed for the next tick), the drop's fence is lifted, and the
mark confirmed (`trashing.settle`). The drop's events were owed with the mark, so the relay sends them whatever the
detach does. Counted on `catalog.owed_steps.settled` and `catalog.owed_steps.failed`.

What the review rounds added. A request detaches by name only while it holds its step (`trashing.step_held_for`, read
once per drop or cascade on the database's clock; `retirement.STEP_HELD` is the lease less a minute), and answers 409
code 14 past it: the catalog may have settled the step, and the name may name another object. The mark stamps the
transaction's start, so a cascade marked over several statements owes every step from one instant. The tick ends the
row of a destroyed table whose location holds only a declaration's marker (the purge refuses such a place) and settles
one the destroy emptied, for the purge to end with its data directories and base record. A namespace's drop the
backend refuses as not empty waits while everything standing in it is owed a drop, and is withdrawn (row deleted,
`namespace_undropped` owed in that transaction) where an object no drop marked stands in it; what the cascade had
detached stays in the trash under its drop id. A step that cannot settle moves behind the others owed. A namespace's
undrop gathers its cascade by root and drop id, so an earlier cascade's leftovers under the same root are not its own.

The judge of `TrashedUnder` is one read: landed if and only if the row is marked by that drop's id. The record's stamp,
its withdrawal under a judge's fence and the store-clock comparison in `_unregistered` are gone with the records.

Arming protection on an object a drop has marked answers 409 (code 14): `protections.arm` is one statement conditioned
on `dropped_at IS NULL`, so of an arming and a drop racing, the one the database takes first decides the other.

### Destroying drop

A destroying drop (`purge=true`, or a grace of 0) marks its table's row as residue (`residue = true`, grace 0) in the
statement that judges its protection, right before its `__manifest` row goes (`destroy_table`'s `before_removal`). The
residue's claim stays held (`table_claims.kept_in_trash`), no undrop restores it, and its bytes wait for the purge
(change 3). A clone a destroying drop marked and did not end is finished by maintenance's
clone-ending finish (`catalog.services.clone_endings`): with a dataset still at the location it releases the tags and
leaves the bytes, record and claim to the purge; with none it ends the table's row too
(`object_endings.end_a_destroyed_table`).

### Undrop and release (AC2)

- Undrop: `trashing.claim_undrop` claims the row in one statement where it is restorable on the database's clock
  (dropped, owed no step, not released, not residue, deadline ahead), takes the location's claim back, re-registers
  the name, and `trashing.finish_undrop` deletes the row, owing `table_undropped` in that transaction. A failure before
  the registration withdraws the claim (`trashing.withdraw_step`); one after it leaves the claim for the timer, which
  finishes the undrop where the object resolves to its uuid again and withdraws it where it does not. A claim that
  finds the row not restorable answers what the row says: 404 gone, 409 (code 14) while another step is owed, 409
  (code 19) past the deadline or for a residue. The namespace undrop claims every row of its cascade the same way.
- Release: `trashing.claim_release` claims the row in one statement where its deadline has passed on the database's
  clock, it is unreleased and owed no step; the catalog revokes the object's grants, tells each person who lost one,
  and `trashing.confirm_release` stamps `released_at`. A failed revoke withdraws the claim, and the next release
  finishes it. Of an undrop and a release racing at the deadline exactly one statement finds its condition true, so no
  settle period follows the deadline.

### The cascade and the warehouse delete

- The recoverable cascade fences each listed table's claim, describes each namespace (its properties ride its row),
  and marks every object of the subtree in one transaction with the cascade's announcement owed, `cascade` naming its
  root: a descendant protected or dropped since the door's check refuses the cascade with nothing changed. The detach
  and confirm follow as at the table door, and the timer completes a cascade that stopped.
- The namespace undrop reads its cascade's rows by `cascade` (`trash.of_cascade`).
- The warehouse delete reads its trash by the prefix of `dropped_as` (`warehouses.trash_owned_by`, `trash.under`) and ends
  each row last, after what the object kept.

### Purge and end (AC4)

The release backstop reads `trash.due_for_release` (least refused, then longest due, paged after the last row read) and
the purge `trash.due_for_purge`, both ordered by the partial indexes above, each with a count of what is due. A refusal
is counted on the row by the catalog (`trashing.note_refusal`: `refusals + 1`, `refused_at`, `refusal`), at the reclaim
doors and for maintenance's own. The end deletes the row last (`object_endings.end_trashed`, its final
`protections.forget`), so a failure before it leaves the row for the next attempt.

## Change 3: a table's bytes are deleted by a task (AC5)

A destroying drop (`purge=true`, or a grace of 0) and the destroying cascade delete no bytes in the request. Each marks
the row residue with a deadline of now, removes the name, confirms its step and leaves the bytes, the claim, the base
record, the policy and the table's grants. Maintenance's trash task of the table (queued by the drop's announcement; the
hourly audit queues one for each residue no task holds, which is how a cascade's tables get theirs) asks the release
door, which revokes the grants and sends each grantee `grant_revoked`, deletes the bytes and data directories under a
reclaim session, and asks the end door; it runs whatever `trashPurge` says, and a refusal reschedules it with a
doubling wait up to a day.

Decided by the owner, 2026-12-04:

- The table door answers `id`, `location` and, added, `transaction_id` (`<table id>$<uuid>`), the spec's answer for a
  drop whose data is not deleted at once (`lance_docs/ns_catalog/spec.yaml`, DropTableRequest); DescribeTransaction
  answers it `Running`.
- The grants go at the release, not in the request: DescribeTransaction is asked on the table's own grants, so a
  dropper whose grants the request revoked could not follow the deletion. Cost: the grants stand on an unreachable
  table until the task runs, and each grantee is sent a `grant_revoked` event.
- The warehouse delete's `?purge_bucket=true` keeps emptying the bucket in the request and answering `objects_purged`:
  the one in-request delete left. AC5 is read as the table drop doors.
- A warehouse delete that keeps its bucket refuses 409, naming them, while a destroyed table's bytes wait there for the
  purge: it ends every record of the warehouse and maintenance reads no deleted warehouse's bucket, so the bytes would
  stay for good (measured: 200, the row ended, 4 objects left).

A location that holds no dataset (a declared table's marker) is emptied in the request and its row ended there: the
purge refuses a location that is no dataset, and a marker is no table's bytes. A clone's tags on its sources are
released in the request, so a source is not held for the task's wait. An erasure reads a derived table that is residue
as `held` until its bytes are purged.

## Tests, one per acceptance clause, each replacing the test of its seam

| AC | Test (real Postgres, the catalog over HTTP unless said) | Replaces |
| --- | --- | --- |
| 1 | a protect and a drop of one table, one held in its transaction until the database reports the other waiting, both ways: one winner, never a dropped table that was protected | — (new guarantee) |
| 2 | an undrop and a release of one row, one held until the database reports the other waiting, both ways: one winner | — (new guarantee) |
| 3 | a drop stopped after its transaction commits is finished by the owed-steps timer; one stopped before leaves the table live and nothing announced | `test_a_recoverable_drop_that_stopped_is_announced_only_where_it_detached_the_table`, `…_that_stalled_past_its_fence_…`; now `test_a_drop_cut_before_its_mark_commits_leaves_nothing`, `test_a_drop_cut_after_its_mark_commits_is_completed_by_the_catalog`, `test_the_catalog_settles_each_step_a_stopped_request_left_owed`, `test_a_drop_that_ran_past_its_lease_detaches_nothing_by_name` |
| 4 | maintenance's release and purge take the least refused rows first, from the query (maintenance's step seam) | `test_a_permanent_refusal_does_not_starve_the_purge` |
| 5 | a destroying drop answers as today and leaves the bytes to the purge | the destroy tests in `test_a_recoverable_drop_and_its_undrop.py` |
| 6 | deletion: the record modules, the stamp and withdrawal, and their tests | — |
| 7 | live: drop, list in trash, undrop a scratch table | — |
