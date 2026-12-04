# LH-620 (#869): location claims and base records are rows, and a step cut part-way is finished

The design #869 is built to. It follows ADR 0230: decision 1 names location claims, base records and data-directory
claims as rows; decision 2 keeps names in `__manifest`, so every change of a name is a row change plus a `__manifest`
call put in order by a step the row says is owed; decision 10 closes a race by a constraint, a lock and a compare in one
statement, or an advisory lock taken before the check, never a stricter level; decision 13 migrates nothing. The Lance
facts it stands on, from `lance_docs/` and measured on the installed pylance:

- a table is a row of `__manifest` naming its location, and the `dir` catalog arbitrates only the ADD of an object id
  (`ns_catalog/catalog/dir/index.md` § Manifest Table Commits): a register at a location another id holds commits, and
  two deregisters of one id both succeed, so location exclusivity is the catalog's;
- the `dir` namespace of pylance 14.0.3 has no rename (`NotImplementedError`), so a rename is a deregister and a register;
- RegisterTable keeps no properties, so a table's uuid lives outside `__manifest`, today in its location claim.

Lakekeeper is read as the reference (`lakekeeper-postgres-study.md`, the issue's "Reference answers"); each choice below is
justified from the ADR and rask's own code.

## Three changes, each deployed and read back before the next

| Change | What | Closes |
| --- | --- | --- |
| 1 | A project's or warehouse's delete runs alone, and a stopped one is finished by the next delete of it (at once where it handed its attempt back, after the lease where its request died); a grant door holds the object's row while it writes | #866's two folded comments |
| 2 | A table's location claim is columns of its `rask.governed_objects` row and a data directory's claim a row of `rask.data_directories`; every change of a table's name (create, declare, register, rename, deregister, a destroying drop) is a step owed on the row, settled by the catalog's `catalog-owed-steps` timer; the 15-minute store-clock lease is gone | AC 1-6, AC 7 for `location_claims` |
| 3 | Base records are rows of `rask.base_records` and `rask.base_entries` | AC 7 for `base_registry` |

AC 8 (create, rename and drop a scratch table, read back live) is read after change 2 and again after change 3.

## Change 1: a delete runs alone, a grant waits for it

**The mark names its attempt.** `deleting_by` on `rask.projects` and `rask.warehouses` already names who started the
delete; it gains the attempt's token beside it (`deleting_attempt text`, `deleting_since timestamptz`), written by one
statement that lands only while no other attempt holds the row (`deleting_attempt IS NULL`) or the one that does is past
the lease (`deleting_since <= clock_timestamp() - 15 min`, on the database's clock). A second delete while one runs
answers 409 code 14, and a crashed one is taken over by the next delete once its lease has passed. An attempt that fails
hands its delete back at once (`deleting_attempt` cleared, the mark kept), so its re-issue runs without waiting out the
lease.

**Every destructive step asks for its attempt, and renews it.** A door is never cancelled with its client, so an attempt
may run longer than the lease. Before each step that changes another store (the bucket catalog's row, a table's detach,
the trash's end, each object a subtree's grant revoke ends, each delete request of the bucket's purge), the delete updates
its row `SET deleting_since = clock_timestamp() WHERE deleting_attempt = :mine RETURNING id`: a row taken over or ended
answers the delete 409 code 14 with nothing more done, and a row it still holds has its lease renewed, so only an attempt
whose request died, or one stuck in a single step for the whole lease, is taken over. The end acts only on the row its
attempt still holds (`hold_for_ending` takes it `FOR UPDATE` comparing the attempt; a project's policy ends in the
renewing statement's transaction). A second attempt reaching a step another left is idempotent by construction (each step
is a re-issue of the delete, ADR 0230 §1), so a takeover finishes the job. Residual, stated: one step is not split, so a
single table's own data directories (a purge's `detach_table` or `forget_trashed`) are deleted under one check; a table
whose directories take the whole lease to delete can be taken over part-way, and the taker deletes the rest.

Why not a session advisory lock for the delete's whole run: it holds a connection across Lance, the store and OpenFGA for
the whole cascade (ADR 0230 §10 allows it only where the order requires it), and a lost connection frees it with no record
of what was done.

**A grant door holds the row.** `POST /management/v1/{project|warehouse}/{id}/access/grant` reads the object's row `FOR
SHARE` in a transaction it keeps open while it writes the tuple (ADR 0230 §10 amended for #866: a grant is such a step),
and refuses a marked row 409 code 14 and an absent one 404. The delete's mark updates the row, so it waits for a grant
already holding it, and the delete then revokes that tuple with the rest; a grant arriving after the mark is refused. A
revoke needs no such hold: a revoke racing a delete removes what the delete removes anyway. The hold lasts only as long as
its session: where the grant's transaction fails after its write (a lost connection, the server's idle-in-transaction
timeout), the grant stands if the object still stands as it held it, the same one (`created_at`) with no delete started;
otherwise the grant fails (500, the commit unanswered) and takes back its tuple where it wrote it, never a tuple the store
held before the grant (that is another grant's, and the read judging the object may fail with the same outage).

Pinned at the existing seam
(`services/catalog/tests/test_writes_racing_on_a_project_or_warehouse_are_decided_by_the_database.py`): a delete taken
over past its lease while a create makes the object again (the first's later steps change nothing: the namespace row and
the bucket stand), a delete past its lease keeping it by its next step, grants racing a delete with the hold kept and
lost, and a grant whose hold ends under it taking back only what it wrote.

## Change 2: the claim is the table's row

### The row

Every table has a row of `rask.governed_objects` from the moment a door brings it into being until its ending; the row's
`object_uuid` is the table's uuid, which today lives in its claim. A namespace's row stays optional (protection, trash),
and its uuid stays its `rask.uuid` property in `__manifest`. Revision 0015 adds:

```sql
ALTER TABLE rask.governed_objects
  ADD COLUMN claimed_path text COLLATE "C",   -- the decoded location, no trailing slash: what is exclusive
  ADD COLUMN name text COLLATE "C",           -- the canonical id __manifest holds the table under (its last, while trashed)
  ADD COLUMN catalog_laid_out boolean,        -- the catalog chose the directory (<root>/<uuid>), or a registrar brought it
  ADD COLUMN revision bigint NOT NULL DEFAULT 1,  -- moved by every change of who the location is held for
  ADD COLUMN owed_detail jsonb;               -- what an owed step needs to be finished: a rename's destination and edges
-- a table's row is its claim; a namespace's has none
CHECK ((kind = 'table') = (claimed_path IS NOT NULL) AND (kind = 'table') = (name IS NOT NULL));
CHECK (claimed_path IS NULL OR (claimed_path <> '' AND right(claimed_path, 1) <> '/'));
CREATE UNIQUE INDEX governed_objects_claimed_path ON rask.governed_objects (claimed_path);
-- the steps a request owes, now on a live object too
owed_step IN ('create', 'register', 'rename', 'deregister', 'drop', 'undrop', 'release')
CREATE TABLE rask.data_directories (
  path text COLLATE "C" PRIMARY KEY,          -- decoded, no trailing slash
  object_uuid uuid NOT NULL REFERENCES rask.governed_objects ON DELETE CASCADE,
  CHECK (path <> '' AND right(path, 1) <> '/')
);
```

Nothing is migrated (§13): the revision deletes every `kind = 'table'` row, whose claim it cannot read, and the tables of
the dev estate are dropped through the doors before the deploy; a table left with no row is unidentified
(`UnidentifiedObjectError`), as one whose claim records no uuid is today, and only the estate admin's deregister reaches it.

The trash's `location` column (the URL `describe_table` answered, which an undrop re-registers by) stays beside
`claimed_path` (the path it decodes to, which is exclusive). `revision` replaces the claim's ETag: a door's resolution
reads it with the row, and `DoorTable.require_held` compares it, so an armed protection or a refusal counted on the row is
no change of the table (the row's `xmin` would be).

### One table per location, and none beneath another

A claim is taken in a transaction that first takes `pg_advisory_xact_lock` on a key for each prefix of the path,
sorted and deduplicated, so two transactions holding overlapping sets take them in one order and cannot deadlock; the
key is the first 8 bytes of the BLAKE2b of the prefix, signed, so it is the same on every replica and version (Python's
`hash` is salted; Postgres's `hashtext` is not promised stable across versions). Then one statement asks:

```sql
SELECT EXISTS (SELECT 1 FROM rask.governed_objects WHERE claimed_path = ANY(:prefixes))      -- equal, or an ancestor
    OR EXISTS (SELECT 1 FROM rask.governed_objects WHERE claimed_path >= :p || '/' AND claimed_path < :p || '0')  -- beneath
    OR EXISTS (SELECT 1 FROM rask.data_directories WHERE path = ANY(:prefixes))
    OR EXISTS (SELECT 1 FROM rask.data_directories WHERE path >= :p || '/' AND path < :p || '0')
```

At READ COMMITTED each statement takes its snapshot after the lock wait, so it sees what a transaction that held an
overlapping key committed. `'0'` is the byte after `'/'`, and the columns compare by code point (`COLLATE "C"`), which in
UTF-8 is byte order, so the range is exactly the paths beneath `p`; `LIKE` is not used (a `\` or `%` in a path is a
name). A trashed or destroyed table keeps its row until its ending, so a location whose bytes wait for the purge stays
claimed. The unique index backstops the equal case.

Every claim runs the check, a create's included: a create's directory is `<namespace root>/<uuid>`, which no other
claim can equal, but a registered table at an ancestor (the root itself) would contain it. The check costs one lock per
path segment and one indexed statement.

### Every change of a name is a step owed on the row

A door writes its step on the row before its first `__manifest` call (`owed_step`, `owed_by` its request's token,
`owed_since` the database's `now()`, `owed_detail` what a settle needs) and clears it, or ends the row, in a second
statement after its last. Each statement acts only on a row in the state the door read: a rename lands only on the row
of the uuid its resolution read, under the name it resolved, with nothing owed (`object_uuid = :uuid AND name =
:resolved AND owed_step IS NULL`); a second rename, a drop or a deregister reads no row and answers 409 code 14. That is
the fence: no step on a table starts while another is owed. A door's `DoorTable` opens refuse a row whose revision moved.

| Step | First statement | `__manifest` | Second statement | A stopped request is settled by the timer as |
| --- | --- | --- | --- | --- |
| create, declare | claim (lock, check, INSERT owed `create`) and the data directories | RegisterTable at `<root>/<uuid>` (after the grants and the marker) | clear | the name resolving to the path: complete; otherwise the marker deleted, the grants taken back, the row ended |
| register | claim (lock, check, INSERT owed `register`) and the data directories | RegisterTable at the caller's location, then the judge | clear | as create; nothing deleted at the location, which is the registrar's |
| rename | mark owed `rename`, `owed_detail` = destination and the parent edges | DeregisterTable(source), RegisterTable(destination) | `name` = destination, clear | the destination resolving: the child edge written, finished; the source resolving: the edges put back, withdrawn; neither: the destination registered (or, taken by another table, the source again) |
| deregister | mark owed `deregister` | DeregisterTable | end the row and the table's records | the name still resolving to the path: deregistered; then ended |
| destroying drop | the trash's mark (`residue`), owed `drop` | DeregisterTable | confirm | as #867 settles a drop |
| recoverable drop, undrop, release | unchanged (#867) | | | unchanged |

A settle runs only past the lease (15 minutes, as every owed step) and acts on what `__manifest` shows, by the row's
uuid and path; a request whose step went past the lease while it still runs answers 409 code 14 at its second statement
(`owed_by` no longer its own) and undoes nothing. The worker is the `catalog-owed-steps` timer, which already settles the
trash's steps, once a window whatever the replica count.

The rename's grants follow ADR 0230 §6: the parent edge moves before the name (a tuple that removes access on a move is
written before the commit), the destination's child edge is written once the name is registered there (a tuple that
gives access is written after), and a settle finishes a missing edge instead of leaving it to the drift repair. The
`owed_detail` of a rename names the destination and the two namespace uuids, so the timer can move or put back the edges
with no request left.

What this removes: the store-clock lease (`LEASE`, ADR 0179's R10 for claims), the fence and its token, the hand-over
under an ETag, the released-claim record, and every `is_gone` judgement a taker made of another holder: no request takes
a location another row holds, whatever state that holder is in; only the holder's own settle ends it.

### What a door sees

`table_claims.resolve` reads the row by `claimed_path` (one indexed read, as the claim's one object read was);
`ResolvedTable.claim` becomes the row's claim columns and revision. A row owing `create` or `register` whose name
resolves serves every door that only reads or writes data (the request that made it may still be writing its first
version, as today); a row owing any other step refuses each claim-changing door 409 code 14. Maintenance reads the rows
(SELECT on `rask.governed_objects` it already holds, and on `rask.data_directories`).

## Change 3: base records are rows

A base record is keyed by the table's location, not its uuid, because a deregister keeps it for the bytes left in place
(a clone registered there again tags its sources from the record, since its own first transaction may have expired): it
cannot be a child of the claim's row, which a deregister ends. So:

```sql
CREATE TABLE rask.base_records (location text COLLATE "C" PRIMARY KEY);   -- decoded; a table with no foreign base has one
CREATE TABLE rask.base_entries (
  location text COLLATE "C" NOT NULL REFERENCES rask.base_records ON DELETE CASCADE,
  path text NOT NULL, store text NOT NULL, role text NOT NULL, is_dataset_root boolean NOT NULL,
  name text, origin text NOT NULL, source_table text, tag text, version bigint, branch text,
  PRIMARY KEY (location, path, store, is_dataset_root, role)
);
```

`claim_bases` is an `INSERT ... ON CONFLICT DO UPDATE` of the entries whose pin changed, in the claim's transaction where
the door holds one; `release_claim` deletes what that call added; `forget_base_record` deletes the record, its entries
going with it. The data directories it names are already rows (change 2).

## The four facts

- **GitOps**: nothing here is declared; the rows are the catalog's state, rebuilt from the doors.
- **Cloud native**: the platform's Postgres, through the pool every row uses.
- **Lance-namespace/table-idiomatic**: names stay in `__manifest`, a rename stays the two calls Lance offers, and a
  table's commit stays the manifest's put-if-absent.
- **Zero trust**: nothing a vend reaches decides who holds a location: the rows are the catalog role's alone; maintenance
  reads them.
