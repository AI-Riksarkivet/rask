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

### Drop (AC1, AC3)

Order, for a recoverable drop:

1. Fence the location's claim (as today; the claim is #869's).
2. File the drop's announcements `intended` with `TrashedUnder(uuid, drop)` evidence (as today).
3. **One transaction**: `INSERT … ON CONFLICT (object_uuid) DO UPDATE SET <trash columns>, protected = false,
   owed_by = <drop>, owed_since = now() WHERE (NOT governed_objects.protected OR :force) AND
   governed_objects.dropped_at IS NULL RETURNING object_uuid`, then mark its announcements owed in that transaction (kind 1).
   No row back: re-read it in the same transaction (the conflict locked it) and answer the protected table's 409 (code
   19), or the table that changed 409 (code 14). This statement is the drop's commit point.
4. `DeregisterTable`, while the drop holds its fence.
5. `UPDATE … SET owed_by = NULL, owed_since = NULL WHERE object_uuid = :u AND owed_by = :drop`; lift the fence.

A drop cut before 3 commits leaves nothing: no row changed, and the relay finds no row under the drop's id and deletes its
filing unannounced. A drop cut after 3 is completed by the catalog (AC3): a new timer, `catalog-owed-steps`, always on
like the relay, takes each row whose step is owed `FOR UPDATE SKIP LOCKED`, skips it while the drop's fence stands
inside its lease (the door may still be acting, judged on the store's clock as the door judges itself), and otherwise,
holding the row, deregisters the name `dropped_as` if it still resolves to this uuid, clears the owed step and lifts the
fence. Holding the row across the `DeregisterTable` is what excludes an undrop (decision 10: "unless the step's order
requires it"). The drop's events were owed in its transaction, so the relay sends them whatever the deregister does.

The judge of `TrashedUnder` becomes one query: landed if and only if a row holds that drop id. Deleted with it: the
record's stamp (`stamp_detached`), its withdrawal under a judge's fence, `retirement._settle_a_failed_drop`, `_stamp_the_drop`'s
refiling, and the store-clock comparison in `_unregistered`.

Between steps 3 and 4 the name still resolves in `__manifest` (the issue's names flag). A commit to the table is refused
(the trash state joins `table_governance`'s read, the consequence ADR 0230 names), and a create of the name meets the
backend's 409 until the deregister lands. A door that commits nothing does not read the row (ADR 0230 consequences).

### Undrop and release (AC2)

- Undrop: one transaction holds the row `FOR UPDATE`, judges it restorable on the database's clock (dropped, not
  released, deadline ahead, not residue, no step owed), re-registers the name (the backend's put-if-absent arbitrates
  the name, so a table holding it refuses the undrop), deletes the row, owes `table_undropped` and the register marker,
  commits. While a drop's step is owed it answers 409 (code 14), as today.
- Release: one transaction holds the row `FOR UPDATE`, judges it releasable (dropped, not released, deadline passed, no
  step owed), revokes the object's grants in OpenFGA while holding it, stamps `released_at`, commits. Whoever holds the
  row first wins; the other judges the row the winner left and is refused. `RELEASE_SETTLE` goes: the settle existed
  only to let an undrop admitted at the deadline finish before the release, which the row lock now decides.
- Stated bound, as today: an undrop whose process ends between its `RegisterTable` and its commit leaves the name
  registered while the row says dropped. Its retry converges (`TableAlreadyExists` on its own uuid), and maintenance's
  release and purge refuse a registered table. #869's owed undrop step closes it.

### The cascade and the warehouse delete

- The recoverable cascade inserts a row for each object of the subtree (`ON CONFLICT DO NOTHING`), then locks them all
  `FOR UPDATE ORDER BY object_uuid` before it checks protection, and marks them in the same transaction (the issue: "locks its
  subtree's rows before checking"); a namespace's properties ride its row.
- The namespace undrop reads its cascade's rows by `cascade` and restores them shallowest first, each row deleted in
  the transaction that re-registers it.
- The warehouse delete reads its trash by `dropped_as`'s prefix and ends each row with the rest of what the warehouse
  holds.

### Purge and end (AC4)

The release backstop and the purge read their due rows with `ORDER BY refusals, deadline, object_uuid LIMIT :cap` from the
partial indexes above; a refusal is `refusals = refusals + 1, refused_at, refusal` at the catalog's reclaim door.
`drain_order` and the in-memory sort go.

## Change 3: a table's bytes are deleted by a task (AC5)

A destroying drop (`purge=true`, or a grace of 0) and the destroying cascade stop deleting bytes in the request: each
removes the name and files a row with `residue = true`, deadline and `released_at` now (its grants go in the request,
after the name, as today), and maintenance's purge deletes the bytes and ends the row. The doors answer what they
answer today. Bound to settle before the change is built: the warehouse delete's `?purge_bucket=true` empties a bucket
in the request and answers `objects_purged`, which ADR 0230 §1 as amended for LH-617 describes; moving it would change
that answer, which the row forbids.

## Tests, one per acceptance clause, each replacing the test of its seam

| AC | Test (real Postgres, the catalog over HTTP unless said) | Replaces |
| --- | --- | --- |
| 1 | a protect and a drop of one table, one held in its transaction until the database reports the other waiting, both ways: one winner, never a dropped table that was protected | — (new guarantee) |
| 2 | an undrop and a release of one row, one held until the database reports the other waiting, both ways: one winner | — (new guarantee) |
| 3 | a drop stopped after its transaction commits is finished by the owed-steps timer; one stopped before leaves the table live and nothing announced | `test_a_recoverable_drop_that_stopped_is_announced_only_where_it_detached_the_table`, `…_that_stalled_past_its_fence_…` |
| 4 | maintenance's release and purge take the least refused rows first, from the query (maintenance's step seam) | `test_a_permanent_refusal_does_not_starve_the_purge` |
| 5 | a destroying drop answers as today and leaves the bytes to the purge | the destroy tests in `test_a_recoverable_drop_and_its_undrop.py` |
| 6 | deletion: the record modules, the stamp and withdrawal, and their tests | — |
| 7 | live: drop, list in trash, undrop a scratch table | — |
