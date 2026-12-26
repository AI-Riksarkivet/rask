---
name: rask-lance-catalog
description: "The Lance catalog and the governance layer above it — the Lance Namespace spec (54 ops, the 24-code problem+json error model, the `POST /v1/<object>/{id}/<action>` route grammar) and rask's own `project > warehouse > namespace > table` hierarchy (a name's first segment is its warehouse): the guards, the registries, the declaration git holds, protection/trash, and `services/maintenance`. Use when adding or changing a catalog endpoint; raising an error from the catalog; touching the hierarchy guards, the project/warehouse registries, the declaration (the estate declaration the catalog converges, the tenant resources the operator reconciles, `managed_by: git`) or `seed_ownership`; designing create/drop/undrop/cascade or protection semantics; working on compaction, maintenance's work queue and a table's pass, the hourly audit or the daily scan, a table's orphan check and the residue it deletes, or the reconciler; or answering \"is this spec-conformant\"."
---

# rask lance catalog — the spec and the estate's layer above it

Two contracts stack here, and confusing them is how bugs happen:

1. **The Lance Namespace spec** (lance.org/format/namespace/) — operations, error codes, REST
   grammar. Defines ONLY namespaces (recursive) + tables, and explicitly prescribes **no hierarchy
   enforcement** and nothing above a namespace.
2. **rask's hierarchy** — `project > warehouse > namespace > table`. Everything above a namespace is
   OURS: our objects, our guards, our lifecycle. The spec neither requires nor forbids it.

## The spec surface (verified 2026-08-04 against lance.org)

- **Operations: 54/54 ROUTED, each driven by a stock client on the deployed estate** (criterion 2's `phase1`
  module, `tests/e2e-py/test_the_catalog_is_correct.py`, XC-092). `tests/integration/test_spec_conformance.py`
  asserts that every op in the vendored `lance_docs/ns_catalog/spec.yaml` has a served route; the module takes
  its rows from the same file. Measured live 2026-10-17 (helm rev 34), past each door's gate **six answer the
  spec's 406 (code 0)**: the two index builds (the lakehouse builds nothing, ADR 0162), the two multi-table
  commits, `batch_create_table_versions` and `batch_commit_tables`, because the catalog judges one table version
  at a time (`versions.py::_batches_are_not_judged`), and `backfill_column` and `create_materialized_view`, which
  the native `dir` backend stubs, and `alter_transaction`, which the `dir` backend answers SUCCEEDED having applied
  nothing (measured on pylance 13.0.0). **A transaction is `<table id>$<transaction>` and is answered on its table**
  ([[LH-221]]): describe asks `can_get_metadata` and alter `can_write_data` on the table the id names, an id of one
  segment is refused 400 first (`identifiers.transaction_table`), and describe reads through the door's resolution
  (`TransactionTableDep`, `DoorTable.read_natively`). The model has no `transaction` type. `refresh_materialized_view` refuses every caller 403: it needs
  `can_refresh` on a view, and no view exists to hold it. **pylance's `RestNamespace` implements 51 of the 54** (measured on 14.0.3):
  `update_field_metadata` (served here), `batch_create_table_versions` and `batch_commit_tables` fall to the
  `LanceNamespace` base class, which answers code 0 itself and sends nothing, so a client reaches them through
  the spec's generated `lance_namespace_urllib3_client`. `CreateTableVersion` is served under
  `managed_versioning=true` (ADR 0157, LH-471): see "Stock clients commit through `version/create`" below.
  Spelling matters when grepping: the spec op and
  the served route are SINGULAR — `POST /v1/table/{id}/backfill_column` (`spec.yaml:1580`,
  `endpoints/columns.py`) — while `alter_table_backfill_columns` is the native method it wraps.
  **`rename_table` is NOT one of them.** It is backed in-process and answers 200. It MOVES A POINTER, never bytes (2026-09-04):
  `tables.rename.rename_table` retires the source pointer and re-registers the destination at the source's
  own location, so version history, row count and the directory all survive untouched — every V2 reader
  finds a table through its row's `location` (`lance_docs/ns_catalog/namespace/supported-catalogs/lance-dir.md:55`).
  THE TABLE'S ROW IS THE DOOR'S RACE ARBITRATION ([[LH-204]], ADR 0230 §1), not the call order: the `dir` backend
  arbitrates only object-id ADDs, so a register at an occupied location commits and two deregisters of one
  id both succeed (measured on pylance 12.0.0: eight barrier-threaded renames left eight live ids on one
  dataset, where `drop_table` on any destroys the others' bytes). A table's row in `rask.governed_objects` holds its
  location (`claimed_path`, the decoded path, under a unique index; `lakehouse.records.table_rows.TableRow`), and every
  change of the table's name is a STEP OWED ON THAT ROW (`owed_step`, `owed_by`). The rename marks `rename` before
  either backend call (`catalog.services.table_claims.mark`), which lands only on the row at the revision the door's
  resolution read with nothing else owed, so of N concurrent renames of one source exactly one marks and the rest answer
  409 code 14 before touching the backend; the mark records the destination, the location and where the table inherits
  from (`tables.rename.RenameDetail`). A rename holds no transaction across a store call: it makes its two
  `__manifest` calls, then clears its step in a second statement (`table_claims.settle`, the row held under the
  destination's name from then on), and a failed retire or destination register puts the source back and withdraws
  the step (`table_claims.put_back`; `leave_to_the_catalog` where a call may have landed). **While the step is owed
  nothing else acts on the table** ([[LH-586]]): every other mark, a drop's included, refuses 409 code 14, and a
  registration of another name at the location is refused 400 code 13 (`table_bases.occupied_location_refusal`) and one of
  the same name 409 code 14, so a
  RegisterTable of the destination landed inside the rename cannot attach a second id to the renamed table's bytes
  (measured 2026-11-11 on a registered table with nothing refusing it: that RegisterTable answered 200 over the
  renamed table's bytes, under a uuid none of its grants reach). Two renames into ONE destination are arbitrated by
  `register_table` itself: the loser answers the name's conflict (409 code 5) with its source put back. A request that
  stops between its mark and its settle leaves the step owed; once a request's lease has passed
  (`catalog.services.request_lease.LEASE`, 15 min, judged on the database's clock) the catalog's `catalog-owed-steps`
  timer settles it on what `__manifest` shows (`catalog.api.name_steps`): finished where the destination resolves to
  the row's location, withdrawn where the source does, and where neither does the destination is registered there (the
  source again where another table took the destination), its parent and child edges moved or put back to match. A table
  whose warehouse was deleted while it had neither name is ended as a deregister ends one, since that delete listed it
  nowhere. A
  rename whose own settle finds the step gone answers 409 code 14: the catalog settled it. **A rename keeps its table in its warehouse** ([[LH-593]]): a destination naming
  another warehouse, or no namespace of one, is refused 400 before any right is asked
  (`request_reads.require_rename_within_its_warehouse`, on the shape rung), since a rename moves a pointer in one directory catalog and never
  bytes, so no rename crosses tenants. **A rename into another namespace takes the table's grants along, so it asks
  grant authority** ([[LH-568]]): `can_move` on the table (`manage_grants and can_drop`) in `can_drop`'s place
  (`rungs.rename_relation`, asked by the router) and `can_accept_moved_table` on the namespace it enters in
  `can_create_table`'s (`rungs.rename_landing_rung`), so under managed access a writer brings no table in
  and an owner inside takes none out; a rename that keeps its namespace asks `can_drop` on the table and
  `can_create_table` on that namespace. Where the table inherits from moves while the rename is owed on the table's row
  (`tables.rename.Reparent`, built by `object_grants.parent_edge_mover`), so the name and the edge have one arbiter. Its
  `parent` edge moves in one OpenFGA Write BEFORE the name; its `child` edge on the source is taken away with it and
  the one on the destination is written only once the name is registered there, because a namespace's removal ends
  every object its `child` edges name (`object_grants.end_removed_subtree`) and a table between its two names is in
  neither namespace's listing. An undone rename returns the edge before its step is cleared, and so does a
  move whose answer OpenFGA lost; where OpenFGA does not answer that either, the step stays owed and the catalog's timer
  returns the edge once it does (`tables.rename._withdraw`, `name_steps._withdraw`). A refused move is no proof that the
  edge is right, since an earlier unanswered one may have landed meanwhile: the request and the timer read the edge
  (`object_grants.end_rename_at`), and while it names the namespace the table is not in the step stays owed for the next
  tick. A request returns no edge once the old name is gone, since the timer then finishes the rename. The arrival (`object_grants._arrive_at_destination`)
  writes the `child` edge while the rename is still owed on the row ([[LH-586]]), so no rival rename, drop or cascade acts
  on the table between its registration and its edges being whole. A `parent` edge already at the destination is
  an earlier attempt's and is finished by renaming there again, and so is the move of a table found inheriting from the
  namespace it is named in and the one it enters both (`_settle_an_unmoved_edge` takes the first away); one anywhere
  else refuses the rename 409 code 14 with nothing moved. **A refused registration writes no tuple, and no door
  writes a second parent** ([[LH-586]], owner 2026-11-11): a RegisterTable answered 409 changes no grant, whatever
  its table lacks, and a create that keeps a table, or its owner's Overwrite, writes no tuple either, so none puts the
  readers of the namespace a rename left, or died leaving, back on the table. **A table's grants are written before the
  table** ([[LH-588]]): create and declare write them (owner, `parent` and `child`, under the uuid the door minted) once the table's row
  holds the location under that uuid and before the backend records the table (`object_grants.GrantsBeforeWrite`, the `before_register` of
  `tables.creation.declare_table`); register writes them once its row holds the location and before its native register
  (`object_grants.seed_before_write`). Every refusal and failed write takes them back (`object_grants.take_back_seed`), unless
  a table stands under the uuid. A door killed between its grants and its backend write leaves grants alone, which the
  drift repair revokes where it is switched on: the ghost door keeps a table's grants while its row stands, from the door
  that makes the table until its end, its time in the trash included (`grant_reconcile.judging`); a create or register that stopped
  owing its step is undone by the catalog's timer, its grants revoked with its row. Residual: a registration
  killed between its native register and its row leaves a table no row identifies ([[LH-534]]). Pinned by
  `tests/integration/test_a_table_is_granted_before_it_is_written.py`, and on a real OpenFGA by
  `services/catalog/tests/test_a_rename_into_another_namespace_needs_grant_authority_and_moves_the_parent_edge_whole.py`.
  A destructive drop or cascade refuses 409 while another table's row holds the location
  (`table_claims.require_no_other_holder`). **A door acts on the table its name resolved to** ([[LH-521]], ADR 0173 §7): the drop, deregister
  and rename doors take `ResolvedTableDep` (`catalog.api.dependencies.get_resolved_table`, solved once per request:
  `table_claims.resolve`, blocking and asked through `run_in_threadpool`, reads `__manifest` once and the row at that
  location, `ResolvedTable.claim`, whose uuid is the table's, ADR 0173) and never describe the name again. Each marks
  its step on the row at the revision it read before its backend call: a deregister owes `deregister`
  (`table_claims.mark`, which refuses a protected table unless forced in the statement that marks it, for the warehouse
  delete and a rename too), and a drop marks the row dropped in the statement that judges its protection
  (`trashing.mark_dropped`, owing `drop` until its detach is confirmed). A rename landing after the door's read answers
  the door 409 code 14 ("it changed while this request was being served"), one landing after the mark answers 409
  itself, and a row that is dropped answers every door 409. A deregister of a table an undrop past its lease restored
  settles that undrop on the row first and then resolves the name again before its mark, since settling moves the
  row's revision (`retirement.settle_a_restored_table`). A deregister that stops is settled by the timer: the name
  detached where it still resolves to the location, the tags the table held as a clone released, and the row ended.
  **A cascade removes each table as that door does** ([[LH-586]]): the namespace door's destroying and recoverable
  cascades and the warehouse delete resolve each listed table's name again (`table_claims.still_listed`) and mark its
  row (the warehouse delete owes `deregister`, a namespace cascade marks it dropped) before its `__manifest` row goes,
  so a rename landed inside a table's removal answers 409 itself.
  A listed table whose name names nothing by then left since the listing (a drop of its own, or a rename that carried
  it out alive): the cascade skips it and ends, announces and tracks only what it removed itself; one whose name
  another table took answers the cascade 409. The destroying cascade and the warehouse delete resolve each name as
  its turn comes; the recoverable cascade resolves every name before its first write (concurrently), so a table that
  changed since answers it 409 at that table's turn. Measured 2026-11-11 with nothing holding the table during its
  removal: the rename answered 200, the cascade 200 (the recoverable one 404, the warehouse's 503), and the moved table
  stood with every tuple revoked or a trash record against it.
  Create, declare and register write the table's row (`table_claims.claim`, owing `create` or `register`; a create into
  a table an earlier request declared, or a version committed to one still owing its create, `DoorTable._finalize`,
  takes the declared row, `take_declared`, and never drops its name); the row stands through a recoverable
  drop and both undrops, and a deregister, a destructive drop of a table only declared, and the trash's end delete
  it (a destructive drop of a table holding files leaves it, marked residue, for the purge, [[LH-618]]), with the table's
  `rask.data_directories` rows. ONE TABLE PER PLACE: a claim takes `pg_advisory_xact_lock` on every prefix of each path
  it claims, sorted, then refuses (`catalog.services.table_rows.LocationHeldError`) a location equal to another table's
  in either spelling, containing one, or beneath one, data directories included; two overlapping claims at once hold
  one and refuse the other, and one that waits past the bound answers 409 code 14. A create or register whose request stopped
  owing its step is settled by the timer (`catalog.api.name_steps`), which first takes the step over in one conditional
  write (`table_rows.take_over`: its own token, a lease of its own) so neither the request nor another replica's tick
  acts on the row while it judges. A create that holds a version is completed wherever its name resolves to the row's
  location, whatever became of its namespace, since undoing it deletes its rows; a store that does not say whether one
  stands leaves the step for the next tick. A create that holds none, and a register once its admission was recorded, are
  completed where the name resolves in a namespace that stands, unless the `parent` edge names another one (a missing edge
  shows nothing), and left for the next tick while something above is being dropped. Every other one is undone (the name
  dropped or detached where it resolves, a create's `.lance-reserved` marker deleted, its base record forgotten, the
  table's grants revoked, the row and its data directories ended). A create whose failed first write withdrew it (`table_rows.withdraw`, refused by `take_declared`)
  is undone even where its name resolves. A
  step the timer cannot settle is logged, counted (`catalog.name_steps.failed`) and left for its next tick; a settled
  one counts `catalog.name_steps.settled`. Pinned by
  `tests/integration/test_concurrent_renames_leave_one_id_per_location.py` (with a drop, a recoverable drop and a
  deregister racing a rename, the rival landed after the door read the row and as it acts) and
  `services/catalog/tests/test_a_location_is_held_by_one_table_and_none_beneath_it.py`. The spec's *minimum* is 8 metadata ops; we carry the whole list
  including versioning, tags, branches, indices and transactions.
- **Every other table door acts on that resolution too** ([[LH-530]]): each door that reads or writes a table's data or
  metadata takes `DoorTableDep` (`table_claims.DoorTable`), opens and commits at the location the resolution read, never
  at the name, and each open refuses 409 code 14 (`TableChangedError`) unless the row holding the location is the one
  the resolution read, at its revision, and not dropped (`DoorTable.require_held`, `require_held_as` on the door's own
  transaction where it holds one): a drop, an undrop, a rename and a deregister each move the revision, and a table
  created or registered at the location since holds another uuid. Every write Lance serves on a handle commits through one opened there, main's merge, restore and schema
  metadata included. A native call takes the name and no location, so around it the door asks whether the name still
  resolves to the location under that row (`require_named`): after a native read, its answer discarded and its failure
  told the change first (`DoorTable.read_natively`), and right before a write Lance serves only through the namespace:
  both version finalizes (`version/create`'s and `commit_stamped`'s, the backend's put-if-not-exists,
  `DoorTable.finalize_version`) and backfill (`DoorTable.write_natively`). A plain
  describe answers from the resolution's own DescribeTable (`ResolvedTable.described`, [[LH-611]]) while the location
  still holds that table (`require_held`); one pinned to a version or asking `with_table_uri` describes again and answers
  for the name off that describe (`require_described_at`). What a committed write reads afterwards (`tables.versions.readback_of`
  on the commit's own handle, `read_version_and_schema` for a commit whose transaction the catalog did not stage and for
  the table an ExistOk create kept) is unguarded: a 409 after a commit would make a retry commit twice. An `Overwrite` create writes at the table it asked `can_drop` on, and one whose door found
  no table creates in Create mode, so a table created under the name meanwhile answers TableAlreadyExists rather than
  being overwritten without `can_drop`. The catalog has no by-name open; a test arranging a table by its name opens
  through `services/catalog/tests/tables_by_name.py`. The merge reads each `*_filt` as its clause's own condition and
  `when_not_matched_insert_all` as false when absent (`spec.yaml`), on main as on a branch; the `dir` backend's native
  merge reads an absent insert flag as an insert. Residual, stated: a write through a handle can land between its guard
  and Lance's commit, and reach another table only where a registered location is deregistered and registered again in
  that window; a native write can reach another table only where a drop and a create land between its guard and the
  backend's own resolution of the name, one describe later; a native read's answer is kept only where, after it, the
  name resolves to the location under the row at the revision the resolution read (`table_claims._same_table`), and the
  name leaves a location only by a drop, a rename or a deregister, each of which moves that revision. Pinned by `services/catalog/tests/test_a_door_acts_only_on_the_object_its_name_resolved_to.py`, which
  lands a drop and a re-create after the router authorized each door, and, on a handle write and a native read, a
  recoverable drop and a create, and a deregister and a register at the same location. A namespace door reads its
  namespace through `objects.identify_namespace(resolver, …)`, the uuid the router judged, and asks
  `hierarchy.require_namespace_as_identified` before it acts (409 code 14 once the name holds another); the same file
  races its drop, protection and policy doors, and a cascade raced before it raises its fence. A cascade asks again
  as its walk reaches each namespace: the recoverable one compares what it describes before each drop with the uuid it
  listed, the destroying one re-reads its root before the root's drop. `objects.standing` reads afresh, for a walker
  under an authorized container and a door confirming after its write. Residual, stated: the backend drops a namespace
  by name only (`DropNamespaceRequest` has no identity condition, `lance_docs/ns_catalog/spec.yaml:2600`), so a drop
  and a create landing within the one read before a native drop still reach the new namespace at each descendant a cascade
  drops. The namespace a drop or an Overwrite names is checked after its own fence is raised, which refuses a rival drop. The destroying cascade's descendant namespaces are dropped unchecked by name. Lance looks
  whether a namespace is empty and then deletes its row, so a table recorded in between is left in no namespace
  (`lance-dir.md` § DropNamespace). So every drop, plain or cascading, and an Overwrite raises a fence on the namespace's
  row (`rask.governed_objects.cascade_fence`, `catalog.services.namespace_fences`) in a transaction committed before
  anybody looks at what the namespace holds, and lowers it when it ends, refused or not. The statement that raises it
  also judges the namespace's protection, and a protection is refused while the fence stands (`protections.arm`). A
  second drop of a fenced namespace is refused 409 code 14, and so is a recoverable drop of anything beneath it, or a
  recoverable cascade that reaches it (`namespace_fences.keep_out_drops`, `trashing.mark_dropped`). The destroying cascade renews the fence
  after each table it destroys (`namespace_fences.renew`), so a fence holds past the lease while its cascade works, and one
  a crashed pod stopped renewing lapses one lease after its last renewal; a create, register, rename in, namespace
  create, table undrop or namespace undrop under a fenced namespace is refused 409 code 14, checked once the new
  object's row is written (a rename in: once its destination is registered, through `rename_table`'s `admitted`, which
  records the rename `undoing` on the row's `owed_detail` before it puts the source back, so the catalog's timer
  withdraws a rename whose undo failed and never finishes it under the fenced name, `name_steps._undo`; a table's undrop:
  once it registered the table; a namespace's undrop: once it rebuilt its namespaces and registered every table beneath,
  before it tells any; either undrop asks there too that its namespace is the one it was judged on
  (`object_grants.require_undrop_admitted`), and, refused or unanswered, detaches or drops again what it restored and
  gives it back to the trash, leaving its claim on what it could not take back for the catalog's timer), so a
  create the drop did not see refuses and undoes itself
  (`object_grants.require_no_drop_above`, which refuses a create in a warehouse being deleted too, a door from the
  delete's start until it finishes, the catalog's timer only while an attempt runs it, since a delete that failed half way
  keeps its mark and may not finish before the timer settled the table; pinned by
  `test_a_rename_into_another_namespace_needs_grant_authority_and_moves_the_parent_edge_whole.py::test_a_cascade_fences_its_namespace_before_it_lists_and_a_refused_cascade_lowers_its_fence`
  and `::test_what_arrives_while_an_empty_namespace_is_dropped_is_refused_and_leaves_nothing`). A refusal
  part-way through a cascade leaves the tables and namespaces already removed as the walk listed them (each table under
  its own mark), and its filing is judged by the relay of events owed from what the store shows: each table it removed is announced, and
  so is the root's drop, under this door, though another request dropped the root (`NamespaceResolves` holds once the
  name names another namespace).
- **Every table and namespace has a uuid the catalog mints** ([[LH-519]], ADR 0173). A table's is its row's key in
  `rask.governed_objects`: create, declare and register mint it and write the row (`table_claims.claim`; a declaration
  writes its row before any backend call, and a failed one removes its marker and ends the row, [[LH-520]]), a create
  into a table an earlier request declared keeps that declaration's (`take_declared`), a rename keeps it and changes the
  name the row holds, a recoverable drop and both undrops keep it, and a destroy or deregister ends the row, so a
  re-created name or a re-registered location gets a new one. A row nothing ended keeps its location from every new
  table, whatever its name: a stopped door's row owes its step, which the timer settles and so frees or keeps the
  location ([[LH-586]]). Revision 0015 of the schema deletes every table row it finds (nothing is migrated, ADR 0230 §13), so a table made
  before it is unidentified until the estate admin deregisters it or a cascade of its namespace or warehouse detaches it (`namespace_subtrees.detach_unidentified_table`, after a recoverable cascade's mark, or by the timer that completes a marked drop, kept by no trash and announced as `table_deregistered`; its bytes going only with the warehouse's `purge_bucket`). A namespace's is its `rask.uuid` property in its `__manifest` row: both create doors and the provenance boot
  mint it (`identifiers.with_minted_uuid`), an undrop restores it from its trashed row's `properties`, and an Overwrite mints a new
  one. DescribeTable and DescribeNamespace answer each as `rask.uuid`, and every create, declare, register and namespace
  door refuses a caller's `rask.*` property (only an admin's `rask.requires_run` on a namespace). Pinned by
  `tests/integration/test_the_door_that_makes_a_table_or_namespace_mints_its_uuid.py`.
- **Every grant is held by the object's uuid** ([[LH-524]], ADR 0173 §8): OpenFGA objects are `table:<uuid>` and
  `namespace:<uuid>` (`fga_ids.table_object`, `fga_ids.namespace_object`), the parent and child edges join uuids, and a
  namespace directly in a warehouse (a two-segment name) has `warehouse:<id>` as its parent. Every door stays addressed by name and resolves it ONCE per request
  (`catalog.api.dependencies.Resolver`, `ResolverDep`, which `authorize`, the write judge and `ResolvedTableDep` share),
  so a door acts on the table it authorized. A refused rung on a table or namespace the request names, whatever the door
  asks (a read, a write, a create in its parent, both names of a rename, a grant, a revoke), is told as a 404, and a
  `mode=Skip` namespace drop as a success, alike for an absent and a hidden name, so the answer never
  depends on whether the name holds an object ([[LH-236]], [[LH-643]], `decisions.refuse_as_absent`, called only by
  `require_rung` and `require_trashed`; the audit record stays a denial of the relation asked,
  except that a skipped drop of a name that holds nothing refused nothing and records none): seeing a namespace is not
  seeing its children, since the model grants `can_get_metadata` upward from any one child. A caller who sees the object
  keeps the 403 naming the relation. A rung asked on an OpenFGA id (a clone's source, the estate verb) and the batch doors
  keep their 403. It converts for a caller
  holding `can_get_metadata` on ANY ancestor namespace that stands, a hidden one between them never ending the walk, or on
  an object a recoverable drop trashed at the name or an ancestor's, whatever stands there now ([[LH-536]]: a cascade
  leaves children whose parent went too). The warehouse, a name's first segment, is one of the ancestors asked
  (`Resolver.object` answers a one-segment name as `warehouse:<id>`), so a name directly in a warehouse is answered 404
  to a reader of the warehouse; a caller holding nothing on it is answered 403 for any name in it, and for a warehouse
  that does not exist, alike. Pinned by
  `services/catalog/tests/test_an_absent_object_is_not_found_rather_than_forbidden.py` on a real OpenFGA. A rename writes no tuple, except
  that a rename into another namespace moves the table's parent and child edges while the rename is owed on the row
  (`object_grants.parent_edge_mover`, [[LH-568]]); a table created again
  under a dropped name is another uuid and inherits nothing; a name holding a space never reaches OpenFGA. Every
  listing judges its own candidates on their uuids and fills its page (`visible_pages.judged_rows`, [[LH-223]]). One request
  judges at most `visible_pages.MOST_JUDGED` candidates (1,000), so a page may
  be short or empty while a `page_token` follows, and a reader stops only where there is no token. The token is the key the
  listing stopped at, which may name a hidden object, so it is sealed (`catalog.api.pagination.ListingTokens`, under a key
  derived from the commit-id key; two listings whose key is only a uuid, `maintenance/due` and `labels/objects`, answer it
  as it is). The listings whose candidates may mostly be hidden (the root, a container's namespaces, `GET /v1/table`,
  `/management/v1/tables`, `/warehouses`, `/projects`, `/maintenance/due`) first ask for OpenFGA's list for the caller
  (`visible_pages.seen_by`), used where `fga_reads.whole_object_list` judges it whole (answered before
  `auth.fgaListDeadline`, which the chart holds equal to OpenFGA's own and the catalog's OpenFGA client carries, and under the 1,000
  cap). A listing of projects, warehouses or namespaces is decided by that list (`among=`); one of tables is only narrowed to it and
  still checks each table it serves (ADR 0237). A list that stopped at its deadline is a 503 wherever it would decide. `GET /v1/table` and `/management/v1/tables` share one page (`catalog.api.table_pages`),
  read from the rows not dropped: a row owing a create, register or deregister is looked up by its name, once the caller is found
  to hold the listing relation on it, and answered only while that name opens this row's table, with authorization off
  too; no other row costs a store request. `include_declared=false` reads the storage of the tables the caller may see,
  here and in a namespace's listing (`judged_rows`' `kept`, asked after the permission check). Where the store can never tell
  (the bucket is gone, or refuses the catalog), these two leave an unfinished table out and keep a settled one, each logged
  as `listing_unreadable_table` with `left_out`; an outage answers 503. A warehouse's statistics look nothing up and leave the owing rows out. A page's names are resolved together: a table's from its rows in one statement
  (`objects.listed_tables`), a namespace's from one read of its warehouse's index (`objects.listed_namespaces`); `/management/v1/me` and the estate admin's raw ListObjects explorer call it too. Grant, review and
  access answers carry `object` (the uuid object) and `name`; a control event's `object_id` is the uuid object with
  `object_name` beside it.
  A check-only service asks the decision door's `/management/v1/decisions/check` about objects by uuid, or about
  `tables` by name ([[LH-531]]): the door resolves each name through the request's `Resolver`, decides on the uuid and
  answers keyed by the name, with the table's and its namespace's uuid only when allowed (a name naming no table, one
  in a quarantined warehouse and one no uuid identifies answer refused). What a caller is answered is its scope's ([[LH-563]]): every object for one holding `can_decide_access` on the estate root, otherwise each object it holds that relation on, which `decider` on a project or a warehouse confers on everything beneath, granted at the project's or warehouse's access door; an object outside the scope is answered refused unasked, as an absent one is (`tests/integration/test_a_check_only_service_decides_through_the_catalog.py`).
  Pinned by `services/catalog/tests/test_a_grant_is_held_by_the_objects_uuid.py` and
  `services/catalog/tests/test_a_listing_judges_its_own_candidates.py`.
- **An object that records no uuid holds no grant, and only the estate admin's deregister and a cascade of its namespace or warehouse reach it** ([[LH-534]]). A
  table whose location no row holds raises `object_uuids.UnidentifiedTableError` (the spec's `InvalidTableState`, 409
  code 19) at every door that resolves it, and a namespace with no `rask.uuid` `UnidentifiedNamespaceError` (`Internal`,
  500 code 18: no door leaves one); both are `UnidentifiedObjectError`. A listing leaves it out and logs
  `listing_left_out_unidentified_object` at ERROR with its name and location, so it never fails the listing for every
  caller. `POST /v1/table/{id}/deregister` on such a table asks `can_deregister_unidentified_table` on the estate root in place of
  `can_deregister` (`write_doors._rung_check`) and refuses anyone else 403; the door
  detaches the `__manifest` row and announces `table_deregistered` naming it
  `table:<name>` with no `object_uuid`. A keyed deregister records its answer on its claim before the detach, the object
  captured being the name's address, so a resend whose name now holds nothing is asked the estate verb again and
  answered what the first answered. It emits no lineage marker, since an output no uuid names names no object any grant reaches
  ([[LH-166]]). A namespace that records no uuid has no such door. Measured live 2026-10-24: a rename on helm rev 4
  (before LH-528's second commit) re-registered its table at a location nothing held for it. Pinned by
  `services/catalog/tests/test_the_estate_admin_deregisters_a_table_no_uuid_identifies.py` and the listing test above.
- **A table the catalog makes lives at `<namespace root>/<table uuid>`** ([[LH-520]], ADR 0173 §5), the namespace root
  being the root of the warehouse its name's first segment names (`NamespaceRootDep`; CONTEXT.md's
  `<warehouse root>/<table uuid>`), the catalog's own root for the estate's warehouse. Create and declare
  run the `dir` catalog's own DeclareTable steps with the catalog choosing the location (`tables.creation.declare_table`): mint
  the uuid and write the table's row holding the location (owing `create`) before any backend call, write
  `.lance-reserved` there, then record the `__manifest` row
  through RegisterTable's relative location, which answers `is_only_declared` until data lands (measured on pylance
  13.0.0). The backend's own DeclareTable refuses every location but its `<hash>_<object_id>`, so the catalog never calls
  it; a declare naming a location is refused 400, a table id of fewer than three segments 400 (a table lies in a namespace
  of a warehouse; `dir` resolves a root-level one by `<name>.lance`, never by its row), and create and declare `properties` are kept nowhere (RegisterTable keeps none, `spec.yaml:2719-2724`;
  create still stamps them on the schema metadata, [[LH-503]]). So no name reaches a vended prefix. A REGISTERED table
  keeps its registrar's location, which `describe_table` answers percent-encoded; every vend
  (`vending.split_s3_location`) and every catalog read and write of a table object (`table_objects.dataset_fs`,
  `object_store_path`, so `version/create` too) uses the key it decodes to once, and so does a destructive drop: the
  table door and the namespace cascade judge the bytes, remove the row with DeregisterTable and delete under the decoded
  key and the spelling themselves (`tables.destroy.destroy_table`, [[LH-532]]), since the backend's own drop deletes where
  `Path::join` percent-encodes the location. The door marks the table's row dropped as residue (`residue`, grace 0) in the statement that judges its protection, with the drop's event owed, right before its `__manifest` row goes (`destroy_table`'s `before_removal`). **No table drop deletes bytes in the request** ([[LH-618]], AC5): where the location holds a dataset, or files a failed create left at a place the catalog laid out (`table_layout.are_the_tables_own`; a registered place holding no `_versions/` is refused, here and by the purge), the door deletes nothing, confirms its step and answers `DropTableResponse.transaction_id` (`<table id>$<its uuid>`, `Running` at DescribeTransaction), leaving the row (which keeps holding the location), the base record, the policy and the table's grants; undrop refuses it (409). Maintenance's trash task of the table (queued by the drop's announcement, by the hourly audit for a cascade's tables) asks the release door, which revokes the grants and tells each person (`grant_revoked`), then deletes the bytes and data directories under a reclaim session and asks the end door, whatever `trashPurge` says (`maintenance.services.purge.purge_record`); a refusal reschedules it with a doubling wait. A clone's tags on its sources are released in the request (`clone_endings.release_the_tags`), else its ending stays for maintenance's clone-ending finish (`clone_endings.finish`). A location holding only a declaration's marker is emptied in the request and the row ended there (`retirement.end_destroyed`), with no `transaction_id` and its grants revoked by the door. The one delete left in a request is the warehouse door's `?purge_bucket=true`, which empties the bucket and answers `objects_purged` (owner, 2026-12-04); a warehouse delete that keeps its bucket refuses 409 (`BytesAwaitingPurgeError`, `holds` naming them) while a destroyed table's bytes wait there, since it would end their rows and maintenance reads no deleted warehouse's bucket (`warehouses._require_no_bytes_awaiting_the_purge`). The purge deletes `_versions/` last. The control prefixes a drop, the purge and discovery refuse are one set, `lakehouse.records.control_prefixes`. The register door refuses a location in
  a uuid-spelled directory directly under the namespace root (`identifiers.is_spelled_as_a_uuid`): that is the catalog's
  layout. Pinned by `tests/integration/test_warehouse_routing.py`,
  `services/catalog/tests/test_a_stock_client_opens_on_the_vended_credential.py` and
  `tests/integration/test_a_planted_base_is_refused_and_freezes_nothing.py`.
- **Route grammar:** `POST /v1/<object>/{id}/<action>` — everything a reverse proxy needs (authN/Z,
  routing) is in the PATH, never only in the body. Path/body id conflict → 400. List ops are GET with
  query-param pagination; data ops (create/insert/query) are **Arrow IPC**, not JSON; count/explain
  return plain text.
- **An operation's published name is its route function's, in PascalCase** (`lakehouse.service_app.factory._operation_name`),
  so a function serving a spec operation carries the spec's name in snake_case (`alter_table_add_columns` →
  `AlterTableAddColumns`), and two functions of one name fail the app's build. Renaming a route function changes the
  operator's generated client and its callers. Pinned by `tests/integration/test_spec_conformance.py`.
- **An audit record's fields are its action's model** (`lakehouse.governed.audit_records`, one class per `AuditAction`): a new
  field or action goes there first, then `make audit-schema`. A record that does not fit is written all the same and
  logged as `audit_record_off_schema`, which fails the test that made it (root `conftest.py`, `off_schema_audit_records`).
- **Identifier:** segments joined by the delimiter `$` — `["a","b","t"]` ↔ `a$b$t`. The root namespace is the
  delimiter itself. `$` is the spec's (`spec.yaml:2314-2318`) and no setting changes it ([[LH-526]]): the router's
  shape rung (`request_reads.require_request_names`, between `authenticate` and `authorize`, so 400 before 403) refuses a
  `?delimiter` other than `$`, and refuses every segment a naming door is handed (a create, declare, register,
  namespace or view create path id, a rename's destination, a batch's ids) that is not a name: Unicode NFC, 1 to 255
  characters, no `$`, `+`, `/`, control, bidirectional control or invisible character, no edge whitespace
  (`identifiers.require_new_name`, ADR 0173 §4).
  `*` and `?` are names, since no name reaches a vended policy. The catalog reads its path from `raw_path`
  (`catalog.api.path_reading`): a bare `+` is a space, as pylance's Rust `RestNamespace` sends one, a `%2B` stays a
  `+` (so refused), and a `%2F` is refused 400 before routing. The Gateway's `/api/catalog` route forwards the path
  unrewritten and the catalog strips the prefix itself (`LANCE_PUBLIC_PATH_PREFIX`), since Traefik's URLRewrite rebuilds
  the path from its decoded form.
- **A name's first segment is its warehouse** ([[LH-593]], ADR 0206): `acme$bronze$t` is table `t` in namespace
  `bronze` of warehouse `acme`. The catalog routes every `{id}` by that segment (`catalog.api.dependencies._route_for`,
  `get_namespace`, `NamespaceRootDep`): the estate's own warehouse (`settings.estate_warehouse`, always
  `lance_catalog`) is served from `settings.root` and has no row in
  `rask.warehouses`; any other is served from its row's bucket, `s3://<bucket>`, read once per request
  (`dependencies.ServedWarehouse`, kept on `request.state`; a database that does not answer is 503 code 17, so through
  an outage every tenant's door answers it); a first segment naming no warehouse is served from no catalog (`core.namespace.NO_WAREHOUSE`,
  every name absent), so nobody learns which warehouses exist. A deactivated warehouse refuses every operation beneath
  it but an `access/revoke` 403, told only after the router's permission check passed (`route_guard.authorize`, then
  `dependencies.require_active_warehouse`; `Resolver` resolves its names without refusing), so a caller holding
  nothing on it is answered as for any other name. A timer's tick, which holds a name and no request id, routes
  through `namespace_for_warehouse`. A one-segment namespace id is the warehouse itself, governed as
  `warehouse:<id>` (`dependencies.warehouse_object`): only its read doors answer (`list`, `table/list`, `describe`,
  `exists`, `access/my-permissions`), and every other namespace door is refused 400 naming
  `/management/v1/warehouses`; a table or view id needs three segments at least, refused 400 otherwise
  (`request_reads._require_a_name_inside_a_warehouse`, on the shape rung, so 400 before 403). `GET /v1/namespace/$/list`
  answers the warehouses the caller holds `can_get_metadata` on, the estate's included (`warehouses.served_ids_after`), and
  `GET /v1/table` pages the table rows, a deactivated warehouse's among them. A rename keeps its table in its warehouse
  (`request_reads.require_rename_within_its_warehouse`, 400): a rename moves a pointer in one directory catalog and never
  bytes. `MAX_NAMESPACE_DEPTH` is 9 and counts the warehouse: the deepest namespace a door makes has 8 segments, the
  warehouse's included. Each warehouse root's directory catalog holds a row named after the warehouse, carrying a minted
  `rask.uuid` (`warehouses.ensure_catalog_row`), because the `dir` catalog refuses a namespace whose parent has no row
  (measured 2026-11-13 on pylance 13.0.0: `create_namespace(["acme", "bronze"])` raises `NamespaceNotFoundError`
  "parent namespace 'acme'" until row `acme` exists): the warehouse door and the declaration converge write a tenant
  warehouse's, the catalog's boot the estate's. Names in each root's `__manifest` are therefore full ids
  (`acme$bronze$t`). Names are unique per warehouse, and two warehouses may hold the same names. Pinned by
  `tests/integration/test_warehouse_routing.py`.
- **A service-account token is refused when it was minted for longer than an hour** (`RASK_SA_MAX_TOKEN_SECONDS`,
  chart `auth.serviceAccountMaxTokenSeconds`, ADR 0083, [[LH-585]]): the door verifies offline, so the
  lifetime a token was minted with is how long it outlives its pod and account. A batch names at most 100 tables
  (`rungs.MOST_TABLES_IN_A_BATCH`, 400 at the shape rung).
- **Identity headers:** `api_key` → `x-api-key`, `auth_token` → `Authorization: Bearer`; arbitrary
  context maps BOTH WAYS through a `header.<name>` context KEY — `{"header.x-trace-id": "abc"}` is
  sent as `x-trace-id: abc` (prefix stripped) and every response header returns as `header.<name>`
  (`spec.yaml:2482-2489`; `ns_catalog/catalog/rest/index.md` § Context Header Mapping). Identity given both in the body
  and in a header is taken from the header (`catalog/rest/index.md:64`).

## The error contract — NEVER invent a status

The spec defines **24 numeric error codes (0–23)** — 22/23 are `TableBranchNotFound` /
`TableBranchAlreadyExists`, added with the branch ops — identical across Python/Java/Rust/REST;
clients dispatch on the **code**, not the HTTP status. On the wire they are **RFC 9457 problem
bodies** (`application/problem+json`).

**The one rule, at every door** (the catalog's, maintenance's and the issuer mirror's; ADR 0226): a door
raises `lance_namespace` typed errors (`InvalidInputError`, `NamespaceNotFoundError`, …) and lets
`lakehouse/problems/ns_errors.py::install_problem_handlers` translate — it maps all 24 codes
(not-founds → 404, already-exists/not-empty/concurrent → 409, `InvalidInput` → 400,
`PermissionDenied` → 403, `Unauthenticated` → 401, `Unsupported` → **406** (the spec's own status; Q3, 2026-09-02), `Throttling` → 429).
There is no second exception family: every failure body is `lakehouse.problems.envelope.problem_body`'s, with `code`,
and a 5xx `detail` is `Internal Server Error` whatever raised it, its message in the log only. A rask error that needs
its own name subclasses the spec class whose code it answers (`IdentityTokenUnavailableError`, `ProviderUnavailableError`,
the mirror's `IssuerUnansweredError` and `lakehouse.database`'s `DatabaseUnansweredError` are `ServiceUnavailableError`s,
503 code 17, and its `TransactionRolledBackError`, a deadlock or a serialization failure, 409 code 14, each answered
under its own name); one that carries what landed of
the caller's own objects mixes in `ns_errors.ProblemExtensions`, whose members may never name one the envelope owns.
A client dispatches on the problem's `code`, and where two refusals of one door share a code, on its `type`, which the
envelope derives from the error's class name: a delete refused for protection is `ProtectedTableError` (code 19) or
`ProtectedContainerError` (code 3), whose extension member `protected` names the object, and a project or warehouse that
still holds children is `ContainerHoldsError` (code 3), whose `holds` lists them; what holds it is its trash in `HeldInTrashError`, and the bytes of
destroyed tables, which a cascade does not take, in `BytesAwaitingPurgeError`, both code 3 with the same `holds`
(`catalog.api.authz.hierarchy`, [[FE-021]]). A query refused for its size is `TooManyRowsError` (code 13), whose member
`rows_that_fit` is the largest `k` that fits (`catalog.core.query_bounds`), and so is an update or a merge, whose
`rows_that_fit` is the most rows of one request (`catalog.services.tables.rewrite_bounds`). Both ask `catalog.core.scan_bounds`
how wide a row is and what one request may hold, a third of the pod's memory limit; a scan the catalog runs itself takes its
batch size there too. A client's commit at `version/create` is refused the same way, by the third of the catalog's own pods' limit
(`resources.catalog`, not the rows pods'): 8 bytes for each key it writes (`catalog.core.primary_keys`) and 40 for each row it
moves (`catalog.services.row_versions`), its `rows_that_fit` the most rows of one commit. The console reads those, never the sentence.
A caller's SQL is judged before Lance plans it, all of a request's expressions in one call
(`catalog.core.expression_bounds.refuse_unbounded_expressions`, 400). Once the table is open, what they read of its large
values and build of them is held to the request's budget: where Lance picks the batch by
`catalog.core.expression_reads.refuse_a_scan_past_the_budget`, and where the catalog does (`count_rows`, `add_columns`, an
erasure) by `rows_a_batch_building`, which answers the batch and refuses where one row a batch does not fit (400).
Every raised 503 (code 17) is answered with `Retry-After: 5` and the detail "Service Unavailable" (a 5xx's redacted detail
is its status in words), the catalog's database's outage among them ([[LH-615]], ADR 0230 §12), and every raised
`ThrottlingError` (429, code 21: the commit feed's seats, `catalog.api.load_shed.Seats`) with `Retry-After: 1`
(`ns_errors._HEADERS`). A refusal whose `Retry-After` window differs from its status's (maintenance mode, the signing
gate) is built, with `envelope.problem_response`, and one answered in a pure-ASGI layer before the app's handlers (the
write shed) with `envelope.send_problem`; a request past its deadline is answered 503 with none. The probes are not error bodies: `/livez` answers `Liveness` (`stalled` at 503) and `/readyz`
`Readiness`, whose `components` name the catalog's database, a reported dependency (`degraded` while it is down).
The published OpenAPI declares on every spec operation the error statuses `spec.yaml` lists for it, with the problem
body, and 406, which any of them may answer (`lakehouse.problems.spec_routes.UNSUPPORTED_STATUS`, ADR 0020 row 11);
every other operation's 400 for a body or parameter it cannot read names the same `ProblemDetails` (ADR 0232: no door answers a 422, and the router refuses, 400, a query parameter the route does not declare, so a spec body field such as `version` is never read from the query), every operation's 503 names the optional `Retry-After` it
carries (a probe's own 503 is kept), and every operation's `default` names the problem body.
`packages/lakehouse/tests/test_ns_errors_contract.py` pins the map against the ENUM, so the next
spec-added code fails a test instead of a client.
**Never `HTTPException` with a hand-picked status** for domain errors — a 422 was shipped once and
no generated client understood it; fixed to `InvalidInputError` (95ae4cb). `NamespaceNotEmpty → 409`
is the spec's own error for "container refuses while full" — use it, don't mint one.

## rask's hierarchy layer

    project (tenant)  >  warehouse (ONE bucket; a project holds MANY)  >  namespace (self-nesting)  >  table

Three layers, each owned in ONE place:

| Layer | Owner |
| --- | --- |
| shape (what can exist) | the guards in `catalog/api/authz/` — `hierarchy.require_parent_exists` (a table's namespace must exist; rename destinations too), `request_reads._require_a_name_inside_a_warehouse` (a namespace id names a warehouse first and a table or view id has three segments; a one-segment namespace id reaches only the warehouse's read doors), `request_reads.require_rename_within_its_warehouse`, `hierarchy.require_project_exists` (a warehouse's project must have a row whose delete has not started — 404 naming `POST /management/v1/projects`), `hierarchy.require_not_protected` (deletion protection — the `force` rule is under Lifecycle) |
| who | the FGA model's `can_*` relations (`lakehouse/governed/auth/model.fga`) — the app never invents policy |
| what is possible NOW | the registries, checked BEFORE the native write: **project rows** (`rask.projects`: `lakehouse.records.project_records`, written by `catalog/services/projects.py`) and warehouse rows (`rask.warehouses`: `lakehouse.records.warehouse_records`, written by `catalog/services/warehouses.py`), each warehouse naming its project by a foreign key and its bucket under a unique constraint, its root its bucket's, read by a name's first segment |

**A tenant EXISTS when its row does** — not when a warehouse implies it and not when FGA
holds tuples for it. `POST /management/v1/projects` writes the row AND the `project#admin` tuple (the creator's; a
machine identity names the person in `admin` and is never admin itself, LH-433, `object_grants.project_admin_for`; a
service account's subject is never a person, `is_person_subject`) in
one operation (gated on `can_create_project` at the estate root, the estate admin's; a create with `managed_by: git` asks `can_declare_projects` there instead, the rask operator's verb, seeds no admin and marks the project as git's, ADR 0235), which is what stops existence
and permission drifting apart. **A project always keeps an administrator** ([[LH-434]], [[LH-597]], ADR 0213): who administers a project is every
person its `admin` tuples reach, directly or through nested roles (at most 10 in a chain and never in a ring, `project_admins.MAX_ROLE_CHAIN`)
(`catalog.services.project_admins.Administration`, read from the project's tuples down, each role once), never a count
of `admin` tuples, since a role holding `admin` may reach nobody. Every change to a project's `admin` tuples or to who
is in a role goes through `project_admins.confer` or `project_admins.withdraw`: the members door, the role doors'
assign and unassign, a role's ending, the offboarding door and the declaration converge. Each judges the administration
it read and commits in ONE Write that moves `project#admin_revision` (`revision:<n>` to `<n+1>`, a bookkeeping relation
no permission reads) without ignoring duplicates (`fga_writes.commit_unless_changed`), so of two overlapping changes one
commits and the other reads again and judges again; a refused Write is a 400 on the memory datastore and a 409 rollback
on a SQL one. A removal after which the project's `admin` reaches no person is refused 409 code 14. While a project's
`admin` reaches a role, filling, emptying or ending it asks `can_grant_admin` on that project (a refusal answers the
role's 404), so a `security_admin` makes and unmakes no admin by nesting. Filling (`confer`, never `withdraw`) asks the same way for
`security_admin` and `role_creator` held on a project by the role or one it is nested in (`can_grant_security_admin`,
`can_grant_role_creator`), which only an admin grants; `member` and the data rungs are the filler's to hand out. The raw tuple editor skips both, but keeps a role in its project and a chain within the bound.
The estate admin's offboarding door ([[LH-233]]), `DELETE /management/v1/access/principals/{principal}`, revokes
every tuple naming a principal (read type by type), refuses 409 code 14 before revoking anything while the principal is
the last person any project's `admin` reaches, refuses 400 code 13 the caller and every principal whose grants git declares (one holding
a rung on the estate root other than a machine role, or a warehouse `maintenance` tuple, which only the catalog's own seed
and its declaration converge write, the accounts the catalog's settings name, and any principal the mounted declaration
names, the operator's account among them; judged on the tuples and the declaration, so the catalog names no
client, XC-183), and revokes a machine role on the estate root (a relation only a user holds directly,
`fga_model.machine_relations`) like any other grant: the declaration grants one only to the release's own accounts, and any other
holder was granted it at a door ([[LH-563]]). It records the principal as a row of `rask.principals` in the catalog's database (ADR 0230; `INSERT ... ON CONFLICT DO NOTHING`, so a re-run or a racing second request answers the first deletion's row; `GET` on the same path reads it), answers `revoked` as the tuples it removed and
emits `principal_deleted` (signed by the catalog; its announcement's evidence is `PrincipalRecorded`, judged landed by reading that row), on which a notifier erases what it keeps for the person. The reconciler's tuple scan skips bookkeeping relations. There is **no bootstrap exception** in warehouse-create: one
door, and a warehouse-owner cannot ride a create into project admin. **A project is read by the callers its list shows
it to** ([[LH-587]]): the list answers the estate admin (`can_list_all_projects`) every tenant and anyone else the projects they hold
`can_get_metadata` on (`projects.list_projects`): a `member`, a `role_creator`, `modifier` or `describer` there, and whoever
sees something beneath, through the project's `child` edge. `GET /management/v1/projects/{id}` and its `/commits` decide over
`can_list_all_projects` on the estate root, then `member`, then `can_get_metadata` (`projects.readable_project`), so the trail
holds one ALLOW naming the door that opened the read, or for a caller holding none, who is answered the missing
project's 404, one DENY on the project naming all three in `audit.any_of`. A caller let in by `can_get_metadata` alone is
answered in part (`projects._answered`): the warehouses it sees, `admins` and `protected_by` null, and every page of its commits
`complete: false`. What describes the
project as a whole stays on `member`: `/me`, its label definitions, its roles. A DENY stands where a request, or a named
part of a batch, was refused for what its caller may do. A refusal on another ground records none, and neither does a check
whose "no" only narrows an answer or sends the request on to another check (`decisions.holds_any`, `declared.declares`). Pinned by `services/catalog/tests/test_a_project_is_read_by_those_its_list_shows_it_to.py`.

Check order at every create door: **identity (401) → shape (`InvalidInput` 400, the warehouse rule above
included) → authz (403, or 404 for a parent missing or hidden beneath something the caller sees) → parent exists (404, reached with authorization
off) → conflict (409) → tuples → native write → events** for a table
([[LH-588]]); a warehouse's create looks for its project (404) before it asks authz; and a namespace's create door files its `namespace_created` announcement, then writes its owner and
`parent` edge, then the namespace, under the uuid it minted ([[LH-585]], `object_grants.seed_namespace_before_write`): a
seed that fails has written no namespace, a create the backend refuses or an ExistOk that keeps one takes the grants back
(`take_back_unless_namespace_stands`), and a door killed after its seed and before the namespace leaves an owner and a
`parent` edge on a uuid no object holds, with its filing still `intended`. The inverse `child` edge, the one tuple that
shows the parent to whoever holds a rung beneath it, is written only once the namespace stands (`name_namespace_child`).
Where OpenFGA does not answer that write the create still answers 200, and its filing stays for the relay, which writes the
edge and then announces the namespace (`Filing.leave_to_the_relay`).
A revoke deletes it FIRST and the `parent` edge last (`fga_writes.revoke_object_tuples`); an object under a container the
same subtree walk is ending keeps it until its rungs are gone instead, since that edge is what a re-issue finds it by and
it lends sight only of the dying container. A removed subtree's walk cuts its root's edge on a parent it is not ending
before anything else (`object_grants.end_removed_subtree`, `fga_writes.cut_reach`), the warehouse delete's included: a
re-issue of that delete finds a root an outage stopped by the root's `parent` edge on the warehouse, the last tuple a
revoke deletes (`object_grants.orphaned_children`, an OpenFGA read by that user). So an outage that stops a create or a
revoke after its first delete leaves tuples that lend no sight of anything standing; one that refuses the very first
delete leaves the edge and the grants as they were, and the door answers 503. What is left is a `ghost_namespaces`
finding ([[LH-635]]), which the drift repair ends only where `maintenance.driftRepair` is true and
`maintenance.driftRepairDryRun` false; otherwise it is reported each audit, and a dry run lists the objects the audit
found, unjudged. The ghost door first CLAIMS every namespace in the trees it judges, in one transaction in uuid order
(`catalog.services.namespace_judgements.claim`, step `judge` on its `rask.governed_objects` row, a bare row inserted
where none stands, revision 0032): the claim lands only on a row that is live and owes nothing, and a namespace it does
not land on is kept, with the reason. Then it reads the evidence: the create filings on every candidate in one query
(`events_owed.filed_on_each`; one `intended` keeps the namespace) and the index at every root the catalog serves on a
fresh session (`lakehouse.records.namespace_index`, read whole or the revoke is refused); a uuid an index records is
kept. No door can take a namespace out of an index and put it back while the claim stands, because each door that could
refuses or waits on a claimed row (the module docstring of `namespace_judgements` argues it door by door): a drop's mark
requires the row to owe nothing (`trashing.mark_dropped`, 409 code 14), an undrop and the trash's release and expiry
need a dropped row, which a claimed one is not, and a label's attach or detach refuses a claimed namespace (409 code 14).
So a drop or a label write on a namespace answers 409, retryable, while a ghost request judges it: for at most one
request, which acts only within `namespace_judgements.HELD` (a minute short of the lease) and withdraws its claims in
one statement as it returns (`grant_reconcile.judging`), deleting a row its claim inserted that still holds nothing and
clearing the step otherwise. A claim its request left (a pod that ended mid-request) is withdrawn the same way by the
catalog's timer `catalog-owed-steps` once it is past `request_lease.LEASE`, and it ends nothing: the row is the
arbiter, since a ghost namespace's ending deletes its row only where the request's claim still holds it
(`namespace_judgements.end_claimed`, `object_endings.end_judged_namespace`) and its cut is made with that row locked
(`hold_claimed`); the clock (`HELD`, taken as the claim commits) only stops the request early, and evidence read past it
judges no namespace gone. A `table:`/`namespace:` id that is not a uuid's canonical spelling is kept, never ended
(`grant_reconcile.minted_uuid`, `UNMINTED`): every row is keyed by the canonical spelling, so another reads as no row.
Tables keep their own judge: a table's grants are kept while its row stands. Maintenance's report only finds candidates
(`reconcile._read_standing_namespaces`: one read of the rows, one of the indexes); the door decides. The door reads the trees of the
namespaces asked for, at most `limit` namespaces of them (`object_grants.read_ghost_trees`; one past the bound waits,
with every namespace above it), and judges every object in them once (`GhostEnding`): a ghost is
ended as the door that removed it would have ended it, what the catalog keeps under its uuid first
(`object_endings.end_what_it_keeps`), then its grants; a ghost namespace with every ghost its `child` edges name, depth
first, each object once, and kept, with the reason among `kept_by_the_catalog`, while one of them stands. Every object
ended counts against the request's `limit` (maintenance sends `driftRepairMaxPerTick`), and every object it leaves is
answered `deferred`. A table in the trash, or one a destroying drop left to the purge, keeps a ghost namespace above it until the
trash's release or the purge ends the table. A table whose namespace is gone and whose row stands is not the repair's: an
operator reads it in that reason.
**A create lands only in the namespace it was authorized on** ([[LH-585]]): the router authorizes on the parent's uuid
and the backend records the object by name, so once the row stands each door reads the parent's uuid again
(`object_grants.require_parent_as_authorized`: create and declare as `tables.creation.declare_table`'s `after_register`, register
and the namespace door after their native call) and, where a drop and a re-create left another namespace under the
name, or the parent cannot be read, removes what it recorded and takes its grants back. A changed parent answers 409
code 14 (`ParentChangedError`, which an ExistOk create never reads as a race it lost); an undo the store refuses
answers 503 `PartiallyAppliedError` naming what stands and its remedy. Pinned by
`services/catalog/tests/test_a_create_lands_only_in_the_namespace_its_request_was_authorized_on.py`.
Guards run BEFORE `native.call` — rejecting after leaves a real Lance object with no authz parent.

`project` and `warehouse` are **rask's objects, not spec objects** — their endpoints
(`/management/v1/projects`, `/management/v1/warehouses`, …) are ours, and the catalog's registry and
FGA are the only project store (there is no controlplane service, ADR 0157). Keep their errors in the
same problem-body format so one client error path serves the whole API. **`/v1` holds only spec
operations** (ADR 0156, LH-476): every rask-only route is served under `/management/v1`, projects on
`/management/v1/projects`, and a rask route on `/v1` answers 404. Every spec operation is served at the spec's own
method only: pylance 14.0.3's REST client sends POST for `count_rows` and `tags/list` (measured 2026-11-17).
`tests/integration/test_spec_conformance.py` walks the served route table for both directions, and the
read-only maintenance gate (`catalog/api/maintenance_mode.py`) refuses writes on both mounts. It classifies a request by
the ROUTE it matches, never by its path text, since a name can spell a read action (`DELETE /management/v1/projects/list`):
GET, HEAD and OPTIONS read, DELETE, PUT and PATCH write, and a POST reads only when its route's last literal segment is a
listed read action (the vend door at the read tier alone); a POST matching no route writes. Through the window the spec
vend doors vend at most the read tier (`write_doors.spec_vend_tier`), and every one of the catalog's timers is held: it
claims nothing and runs nothing, and the first window after the read-only window does the work (`catalog.api.timers`,
`catalog.services.timer_windows`). The chart's one `readOnlyWindow` renders the flag into the catalog and maintenance's worker
alike ([[LH-572]]). The same classification
refuses every write the catalog would announce while it holds no signing key (`catalog/api/signing_gate.py`, [[XC-095]]):
503 code 17 before the commit, since an announcement signed after the commit could not be made.

**A table is under the run rule when any namespace on its path declares `rask.requires_run = "true"`** (ADR 0156 C8,
ADR 0211, LH-596). The platform has no tiers and reads no layering vocabulary; `catalog/core/write_judge.py` holds
the rule:
- **Declared once, inherited.** Only the namespace's project admin (`can_administer` on `project:<p>`, the project of
  the name's warehouse, `warehouses.project_of`) declares it, or the estate admin (`can_declare_unowned_run_rule` on the
  root) where no project owns the namespace. It is declared at create, on `POST /v1/namespace/{id}/create`, and binds
  every namespace beneath, whatever it declares itself (`write_judge.requires_run` walks the path shallowest first).
  The catalog's own Overwrite is the only way to drop it, and it asks the same admin; no Lance operation alters a
  namespace's properties.
- **What a declaration may say.** `rask.requires_run` takes only `"true"`; `rask.tier` and any other `rask.*` /
  `lineage.*` namespace key are refused 400 (`write_judge.declares_requires_run`).
- **Every write is judged.** `route_guard.authorize` hands each non-read `table` / `materialized_view` door and each
  create of one to `write_judge.judge`, with FGA on or off. The judge asks the route's declared rung first, then
  whether the warehouse is active (`admits`), then, for a write that adds data to its namespace, reads the rule off the
  request's `Resolver.namespace_properties`, the one description of each namespace the router, the judge and an event's
  namespace uuid share ([[LH-611]]), and audits `write_judge` with `requires_run`, whether the write had to name a run
  (`false` for a write that adds no data). What still
  reads `__manifest` in a commit, measured on pylance 14.0.3 (3 store requests a lookup): the resolution, the walk's
  namespaces (each namespace inside the warehouse; the warehouse's own row is never read, since no door can give it the
  rule), the guard before a native call (`require_named`) and the backend's own lookup inside that call: 4 lookups for
  an insert in `<warehouse>$<namespace>`; a stock append makes 1 (describe), 3 (`version/list`: resolution, the
  backend's, the guard after it) and 4 (`version/create`), pinned by
  `test_an_insert_a_create_and_a_stock_commit_read_the_namespace_manifest_only_for_their_resolutions_and_guards`.
- **Pinned by tests.** `services/catalog/tests/test_an_undeclared_door_is_refused.py` walks every mounted route and
  fails on a write that skips the judge; `tests/integration/test_the_run_rule_is_declared_by_its_admin_and_judged_on_every_write.py`
  covers the admin gate and the judged rule over HTTP.
- **Under the rule a write names its run** ([[LH-225]], ADR 0156 C2). A write adding data to a table under the rule
  names its run and inputs, and every named input, under the rule or not, must resolve to a table the committer may read (`can_read_data`),
  or the commit is refused 400 code 13 with one sentence for an absent name and an unreadable table
  (`write_doors.require_declared_inputs`, ADR 0183 §2); the catalog declares each input's uuid for the writing table's
  uuid as rows of `rask.provenance_declared` immediately before each pending commit entry it files
  (`DoorTable.declares`, `file_pending_commit`; a create through its `before_commit` hook), one row a pair of tables,
  `ON CONFLICT DO NOTHING`, a pair already linked skipped (503 code 17 when the database does not answer, nothing
  committed). A declared input is kept for good: nothing deletes a declaration, since no door, commit or reconcile pass
  can tell every commit that failed from one that landed with its answer lost (owner, 2026-11-30). The commit's own
  announcement writes its `rask.provenance` row and confirms its `rask.provenance_links` in the transaction that owes its
  event (`OwedPublisher.owe`; the commit reconcile's `reannounce` the same), the reconciler's only provenance write. A
  clone's links are written by its admission before it is admitted (`table_bases.admit_registered_table`,
  `provenance.link_clone_from_thread`).
  Three doors answer from them, each asking
  `can_get_metadata` on the named table and judging every other table on its uuid (left out, `complete` false; a table reached only through one is `via_hidden`):
  `GET /management/v1/table/{id}/upstream`, `.../downstream` (`?depth=` 1 to 20, at most 500 tables) and
  `.../provenance?version=&branch=` (without `version`, the last commit that changed rows or columns;
  `catalog/api/v1/endpoints/table_lineage.py`). A fourth,
  `GET /management/v1/projects/{id}/commits`, pages a project's own commits newest first by `recorded_at`
  (`provenance.project_commits`; a table's project is its name's warehouse's), each judged on its table. The
  run is `catalog.core.run_context`: on `create`, `insert` and `merge_insert` it comes from the spec Context headers
  `x-rask-run-id` (a UUID), `x-rask-job-namespace`, `x-rask-job` (all three or none: the run is the commit's OpenLineage
  `parent`, ADR 0191), `x-rask-inputs` (a JSON array of `{table: [segments], version, branch}`) and the door stamps it as
  the transaction properties `rask.run_id` / `rask.job_namespace` / `rask.job` / `rask.inputs`; at `version/create` the
  catalog reads the same properties from the staged manifest, which may carry no other `rask.*` key but `rask.author`,
  and refuses a `rask.author` other than the caller (a property any committer can write proves authorship only because
  of that refusal). A compaction and a restore add no data, so they name no run. A rename commits nothing a run can
  reach, so moving a table into a namespace under the rule from one that is not is refused, and so is `register` into one, which
  attaches bytes no run produced through the catalog ([[LH-463]]). `update` and `add_columns` read no run from the
  Context, so the rule refuses them 406. The judge answers allow or refuse. Nothing reads the rule from a name.
- **Labels classify and authorize nothing** (ADR 0211). A project's admin defines its labels
  (`POST /management/v1/projects/{p}/labels/define`, `GET .../labels`, `POST .../labels/{name}/delete`, 409 code 3 while
  any object carries one): a name, a scope (`namespace`, `table`), a kind (`marker`, `free_text`, `enumerated` with
  `allowed_values`) whose scope and allowed values only grow and whose kind never changes. `define` with `renamed_from`
  changes the name of the definition's row (`object_labels.rename`), so the objects keep it; the unique constraint refuses
  a second label of the name, 409 code 2. An object's owner attaches
  them at `can_label` (`POST /management/v1/{table|namespace}/{id}/labels/{set,remove}`; `labels/describe` at
  `can_get_metadata`, `attachments` saying who set each and when), and `GET .../labels/objects?label=` lists the project's labelled objects the caller may see.
  Rows (revision 0018): `rask.label_definitions`, a child of its project's row, unique by (project, name), and
  `rask.labels`, a child of the object's `rask.governed_objects` row and of its definition's
  (`catalog.services.object_labels`, `catalog/api/v1/endpoints/labels.py`); a rename keeps them, and the object's end,
  the definition's delete and the project's delete each delete them by cascade. The listing is a keyset read of the
  project's own rows (`labels_listing`) through `visible_pages.judged_rows`. No door reads a label to decide. Pinned by `tests/integration/test_a_project_defines_labels_its_owners_attach.py`.
- **A table's data contract is checked on every commit, and nowhere else** (ADR 0212, [[LH-594]]). A table's modifier
  sets an ODCS v3 document at `POST /management/v1/table/{id}/contract/set` (`can_set_contract`, `modifier_effective`;
  `contract/describe` at `can_get_metadata`, `contract/delete` at `can_set_contract`; `catalog/api/v1/endpoints/contracts.py`,
  `catalog/services/contracts.py`). The document is read strictly: a `quality` rule, `slaProperties` or `unique` on a
  column that is no primary key is refused 406 (the catalog scans no data and runs no timer), a field outside the
  enforced subset 400, a contract the table does not meet now (main or a branch) 409 code 19, and one that takes back
  what the standing contract promises without a higher major version 400. `required` is a non-nullable Lance field,
  `primaryKey` a field of Lance's unenforced primary key, `physicalType` the column's Arrow type as pyarrow spells it.
  The contract is a row of `rask.contracts` in the catalog's database, keyed by the table's uuid, so a rename keeps it
  and the table's ending ends it (its foreign key's cascade). A set is one transaction: it reads the row, writes
  over it only while it is still the version it read (of two sets at once the second is answered 409 code 14), and reads
  the table again before it commits, so a refusal leaves the contract as it was; a document holding a NUL is refused
  400, since the database stores none. Set and delete announce `table_contract_set` / `table_contract_deleted`. A commit
  that drops, renames, retypes or loosens a contracted column is refused 409 code 19 (`contracts.require_kept`, which
  refuses only a violation the commit introduces over the version it follows, so a table already breaking its contract
  is not frozen) where every commit passes: `managed_versions.judge` (a stock client), `tables.commits.commit_stamped`
  (every catalog door, a restore and the create door's Overwrite included, the last judged before its rows are written
  too). Each reads the contract where the commit is
  judged (`DoorTable.contract` from a thread, `DoorTable.read_governance` on the loop; `catalog.services.table_governance`),
  never when its door resolves the table, so a commit is answered 503 code 17 while the database does not answer and a
  door that commits nothing reads no contract. Pinned by
  `services/catalog/tests/test_a_stock_client_commits_every_operation_through_version_create.py`, two sets at once among
  its cases.
- **Every version names its author, and every door commits stamped** ([[LH-497]]). Each catalog door stamps
  `rask.author` (the verified caller) and `rask.operation` (the lineage operation it announces) on its commit, on main
  and on every branch, through `tables.commits.commit_stamped`: the door's transaction is planned on the ref's latest version,
  committed detached with the stamp and finalized as exactly the next version by the backend's put-if-not-exists, and a
  writer that lost that version plans again. An attempt that cannot land (its finalize lost, or a judge refused it) first
  deletes its own transaction file, the files it wrote and their committed-files record, for an operation that writes its
  own (a `Restore` keeps the files it names), so nothing waits for Lance's 7-day rule ([[LH-564]]). **A commit that lost its race takes its ref's commit turn** for its
  remaining attempts ([[LH-259]], ADR 0186, `catalog.services.commit_turns`, a row of `rask.commit_turns` per table uuid
  and ref, revision 0040, ADR 0230 §4), and a
  stock writer that lost its race, its staged version found taken by `version/create` (409 code 14) or its finalize lost,
  is handed the ref's next turn under its verified caller and its transaction's uuid, which pylance keeps when it stages
  again, unless it staged a Merge, which Lance never retries (`transaction.md` § Merge Compatibility); a handed turn that
  lapses unused simply lapses. Every other writer of the ref waits while a door's commit holds the turn (`HOLD`, 30 s,
  Lance's own commit-retry budget, which pylance's backoff needs on the estate: 6.2-11.7 s between attempts, measured),
  and a turn handed to a stock writer holds the catalog's own writers, not that writer's peers. `/insert` and
  `version/create` wait in the event loop (`DoorTable.wait_for_turn_in_loop`), holding no request thread; a wait only a
  thread can make takes one of 4 seats per process (`catalog.core.config.COMMIT_TURN_THREAD_WAITERS`; with `catalog.maxConcurrentWrites` it stays below the request pool's 24 threads), past which its commit is refused 409
  code 14 (`TurnWaitRefusedError`) when the row it reads once shows the turn held. The database picks the holder: a take
  is one upsert that overwrites only a turn lapsed on the database's clock, so two replicas' takes never both win, and a
  turn never released lapses after `HOLD` with no sweep. A ref's waiters in one process share one watch of its row
  (`commit_turns._Watch`, on the pool's loop): it reads the row in a short read-only transaction, sleeps 20 ms doubling
  to 250 ms and never past the turn's end, holds no pooled connection while it sleeps, and is woken by the process's own
  takes and releases (read per waiter, 53 waiters pegged the catalog's CPU on the estate); only waiting takes that view,
  and who holds a turn is read from the database (`TableTurns.wait_in_loop`'s answer once its wait ends, for a handed turn's release, a take's own
  `RETURNING`). Without the turn a writer
  committing in a tight loop won every version: measured, a `cast(NULL)` add lost all ten plans and a stock writer landed 0 appends beside 639. The
  capturing namespace answers no version after the one planned on, so Lance stages the next one rather than spending its
  own retries on a version committed since. Most pylance operations take no transaction properties (14.0.3: `update`,
  `delete`, `add_columns`, `alter_columns`, `drop_columns`, both metadata updates, `drop_index`,
  `MergeInsertBuilder.execute`), so for those the plan is Lance's own call made on a handle opened through an in-process
  namespace under managed versioning (`tables.commits.captured`), which keeps the staged manifest instead of finalizing it;
  the transaction read off it leaves the rows, schema, indices and version Lance's own call leaves (measured). Building
  a schema op's transaction by hand is not possible: `LanceSchema.from_pyarrow` renumbers field ids, and a `Project`
  built from it read one column's data as another's. A keyed insert and a merge plan `execute_uncommitted` instead,
  since `LanceDataset.commit` of one rebases past a racing writer without its key check (a duplicate key landed). A
  restore is planned as Lance's `Restore`, and `drop_index` keeps the `dir` backend's own refusals (a system index 406,
  a missing one 404). **Every commit of an operation the doors announce records the caller it was authorized for**
  ([[LH-550]], ADR 0187), as a row of `rask.commit_authors` keyed by the table's uuid, the transaction's uuid and the
  version (`catalog.services.commit_rows`, revisions 0037 and 0044; the key is the create-if-absent). The row keeps the
  person the request named (`x-lance-originator`), so an announcement made again names them too, and the ref's key
  (`ref_key`: the branch and its incarnation, `""` for main), so a version put past every door under another commit's transaction uuid (pylance 13.0.0 commits any uuid it is
  given, measured) matches no record; a record written before its finalize also names the SHA-256 of the manifest the
  catalog judged, which the backend lands unchanged (measured), and the reconciler signs only when that manifest is the
  one committed there, so a writer past every door that lands an in-flight commit's version first under its uuid matches
  nothing. A commit keeps one when the door stamps it with its author (`rask.author`). Written once (one held for another caller or
  ref refuses `version/create` 400 code 13, as does a staged commit naming no transaction or a non-canonical uuid; a
  row is written only while its table's row stands, else 409 code 14) and ended with the table by its row's cascade: `commit_stamped` and `version/create` (every stock commit, one naming
  itself as `rask.author` included) before the finalize, an attempt whose finalize did not land deleting its record (at
  `version/create` only the request that created it, and only when the version it was staged for does not hold the
  manifest it judged, which a finalize whose answer was lost landed); the
  create door's write of a new table before the put of version 1, from the manifest Lance staged (`tables.creation._FirstVersionRecord`),
  keeping the record when the put's outcome is unknown and deleting it when the version is not this create's; an unkeyed append, which
  Lance commits itself and whose transaction uuid it mints inside the commit, just after it lands, under the transaction `committed_files.record_landed` read (`commit_authors.record_landed`,
  owner 2026-11-01), a failure logged `commit_author_unrecorded` at ERROR and counted on
  `catalog.commit_authors.unrecorded`.
- **The commit is the outbox** ([[LH-497]]). A write's announcement is a row of `rask.events_owed` (ADR 0230 §7):
  `catalog.services.owed_lineage.BusEmitter` signs it and owes it in a transaction of its own right after the Lance
  commit, which no transaction can share, then publishes the row and marks it sent (`owed_publisher.OwedPublisher.owe`, the process's one publisher, which the control emitter shares); a
  row the database will not write (an outage, a request past its deadline) leaves the event published once with no row,
  counted under `reason="no_row"` (alert `CatalogEventsSentWithoutRow`), and one the catalog sends unsigned while it signs (no author) is published once and owed nowhere
  (`OwedPublisher.direct`). Every caller of `lineage_deps.emit_committed_write` and the reconciler's re-announcement run
  it after their commit, holding no transaction. A versioned announcement's OpenLineage run id is a UUIDv8 of HMAC-SHA256
  under `commit-id-key` (a secret only the catalog reads; a stack with no store derives under the empty key) over the
  table's uuid, the ref, its incarnation and the version (`catalog.core.commit_ids`), and its `eventTime` is the
  commit's own time, so every announcement of one commit is one run, under one envelope id, on the commit feed. The `catalog-commit-reconcile` timer's tick
  (`catalog.api.commit_reconcile`) lists the filings doors made before their commits (rows of `rask.commit_pending`, one
  a request, removed once older than a door's lease and the grace on the database's clock; a door that cannot file one
  makes no commit), reads the row
  holding the location each entry names, while it holds the entry's uuid (`table_rows.at_path`; the `catalog-commit-walk`
  timer takes every table's row instead, `table_rows.every_table`, which is what counts a version committed past every
  door), reads each ref's
  versions after its mark (`rask.commit_marks`, raised only, and dropped where it stands above the ref's head, so the ref is read again
  within the horizon; a register writes its marks
  at each ref's head in its row's transaction) older than `LANCE_COMMIT_RECONCILE_GRACE_SECONDS`, looks each up among the
  table's rows of `rask.provenance` recorded inside the horizon (one query a table, `provenance.recorded_since`, through
  `Database.read_blocking` from the pass's thread; keyed by the table's uuid, ref, incarnation and version, so a renamed
  table is not announced again), and announces every one the catalog holds no provenance of from the version log alone,
  through the same emitter, so its event id is the one the commit's own row holds, and it announces by that row's state
  (`OwedPublisher.reannounce`, a path no door takes, recording the provenance in the same transaction): no row, written
  owed and published, counted once the bus took it and left to the relay where it did not; a row owed, left to the relay
  and not counted; a row sent, its stored body published again and counted and audited once the bus took it; a row
  refused, nothing published and counted on `catalog.commit_reconcile.refused`. A commit whose row the catalog wrote has
  its provenance beside it, so a sent or refused row is announced already; an event published with no row
  (`OwedPublisher.direct` keeps its provenance, a database outage after the commit does not) is announced again, the
  stream then holding it twice under one id. The pass reads no Lance table but the ones it judges. Its announcement is signed for the
  author the catalog recorded authorizing the commit,
  never for the `rask.author` a version carries, which any writer that can put a final manifest can stamp, so a reader
  verifies it on the catalog's signature as it verifies the original ([[LH-551]], [[LH-550]]); each find counts
  `catalog.commit_reconcile.reannounced`, and a version of an announced operation the catalog recorded no author for at
  that version, or whose transaction cannot be read (`commit_reconcile_unidentified`), counts
  `catalog.commit_reconcile.unauthored` (both page, `deploy/alerting/rules.yml`). A mark moves only past versions
  confirmed announced, unannounced by design (a `Clone`, a pure disarm of commit-path cleanup),
  confirmed by its recorded author (a config-only commit needs a recorded author, ADR 0204) or unauthored,
  and in the transaction that deletes each confirmed version's author row: a database that refuses it moves no mark.
  A registered table's first mark is its register's ([[LH-550]]): the register door mints the table's uuid, reads each
  ref's head (`commit_reconcile.registered_heads`, answered by `store_refusal` as its two other guards are, the read of
  the row holding a clone's source and the filing of the clone's ending: 503 code 17 where the store or the catalog's
  database did not answer, 500 code 18 for any other failure; a dataset pylance refuses over its feature flags is left
  to the judge, which refuses it, 400 for flag 256; any other is refused 406 code 0 before the row, at the clone read) and writes the marks there in the transaction
  of the table's row holding the location (`registering.claim_the_location`, owing `register`, through
  `table_claims.claim`'s `then`), before its native register, which is what makes a table one the tick reads. The door then admits the dataset, files its
  announcements and records the admission on the row (`registering.record_the_admission`, `{"admitted": true}` in
  `owed_detail`); the catalog's timer completes a stopped register only once its row records it admitted and its name
  resolves to the location, and otherwise detaches it, forgets its base record and tags, revokes its grants and ends
  the row (`catalog.api.name_steps`), so a dataset nobody admitted is never governed. While a table's row owes a
  `create`, `register` or `rename`, the relay leaves the filings that judge its name (`announcing._resolves`): the
  timer decides first. A rename whose two names other tables took since stays owed (`name_step_rename_without_a_name`,
  alert `CatalogNameStepUnsettled`). The versions a register attaches
  were committed past every door, so none is announced or counted, whatever `rask.author` it carries; its
  `register_table` marker is their announcement. A refused or undone register ends the records under that uuid.
  The catalog refuses an announced write while it holds no commit id key (`api/signing_gate.py`). A table's lifecycle markers (declare, register, rename (one `RENAME`
  dataset change naming the old id as `previousIdentifier`, ADR 0191),
  drop, deregister, undrop), a table's create (judged by `NameResolves` with the create's attempt, `rask.create_attempt` on the table's first version), a tag's and a branch's events (judged by `RefAt`, the ref read fresh from the table's Lance refs at its location: a create by its creation time, a tag's move by its update time, a delete by the incarnation it removed), the tags an erasure's verification drops, the refs an erasure release's tick deletes and recreates (door `release_erasure_pins`) and a deregister of a table no uuid identifies are filed before their change, with the control event each door sends, a refusal before the change withdrawing the filing (`Filing.changing`), a filing recorded and judged with the control lane off too (only its publish skipped), as `intended` rows of `rask.events_owed` written in one committed transaction before the change (`Announcer.announcing`, `events_owed.intend`; the row's `evidence` an `announcement_intents.Filed`: door, target, identity, the judge's evidence and the store's clock at the filing), each marked owed and published by the door after its change (`Filing.send`), or in the change's own transaction where that change is a row (`Filing.owe`: offboarding, role end, project create and delete, warehouse delete, which marks its end owed with the counts it actually had). A door that fails after its change has them judged and sent by the relay of events owed (`catalog.api.events_relay`, `Announcer.settle_left`) once the lease has passed, under the run id and event id the door built, and a filing whose change did not land deleted (ADR 0205, ADR 0230 §7, [[LH-576]]); the namespace and warehouse cascades file theirs the same way; a door that files on an object reads what stands intended there first, reuses an earlier filing's id for the same change, and judges a filing past its lease before its change. Pinned by
  `tests/integration/test_a_commit_whose_announcement_was_lost_is_announced_once.py`. A destroying drop, a deregister and each table of a cascade are judged landed by `Unregistered`, never by the name alone: the table's row is gone or is the residue of a final drop (`Announcer._unregistered`), so a table renamed since, or kept by a recoverable drop, is no retire; while the row owes a step other than a drop, a door is at work on it and the filing stays untold until the step settles, and a drop whose detach is still owed is told once the catalog completes it; a recoverable drop is judged landed by its mark on the row (`TrashedUnder`); a filing whose evidence carries an unknown field is never judged: the relay deletes it unread once past its lease (`event_owed_filing_unreadable`, `catalog.events_owed.filings_unreadable`); one whose judgement raises or a drop at work leaves is counted (`catalog.events_owed.filings_left`) and measured (`catalog.events_owed.oldest_intended_age`, alert `CatalogEventsIntendedPastLease`), and the next pass resumes past it; the trash release's wait for a standing filing (409 code 19) notes nothing on the record. Pinned by
  `services/catalog/tests/test_a_door_that_stopped_after_its_change_is_announced_by_the_relay.py`.

## The declaration: what git declares, and who converges it (ADR 0235)

An install from git holds its tenants with no call to any door, in two parts. **The tenants** (projects, warehouses, a
project's roles, grants on a project, warehouse or namespace) are lakehouse resources (`rask.dev/v1alpha1`) the rask
operator (`operator/`) reconciles at the catalog's doors as the **declaring identity**; the development estate's are
`deploy/tenants/*.yaml` (`make k3s-tenants`). **The estate declaration** (its administrators and its services' roles on
the root) is the chart's ConfigMap `<release>-catalog-declaration`, mounted as a volume at `LANCE_DECLARATION_FILE` so a
change reaches the pod with no roll, and converged by the catalog itself, since no other identity may grant the
estate's first administrator or the operator its role. The model is `catalog.services.declaration.Declaration`
(`admins`, `roles`, `extra="forbid"`). People's other grants, namespaces and tables are never declared.

- **The tick** runs on the catalog's `catalog-declaration-converge` timer (`catalog.api.declaration_converge`,
  `catalog.declarationConverge.periodSeconds`, 60 s), once a window whatever the replica count: each replica's loop
  takes the timer's lock and claims the window on the catalog's database, and only the replica holding both runs it
  (`catalog.services.timer_windows`). It releases what the declaring identity marked (only while git names none), then
  converges the estate's grants, each step in `_attempt`, so one failure is logged (`declaration_converge_failed`),
  counted (`catalog.declaration_converge.failed`, by `lance.catalog.step`) and leaves the rest; a file that cannot be
  read as a declaration converges and releases nothing (`declaration_unreadable`). A tick that changed or failed
  anything logs `declaration_converged` with what it did (`ConvergeTick`). Its actor and subject are
  `catalog.api.declared.DECLARATION` (`system:declaration`).
- **`managed_by: git` and the lock.** The declaring identity's create marks a project or warehouse `managed_by: git`
  (`catalog.services.registries.GIT` in the row's `managed_by`; a warehouse's is written with its row by `warehouses.add` and `warehouses.converge`), and
  `ProjectResponse.managed_by`/`WarehouseResponse.managed_by` answer it (`git`, else `self`). `catalog.api.declared.refuse_what_git_declares`
  refuses a door's change, after that door's own authorization, 403 code 15 audited `managed_by_git`: on a warehouse its
  plain re-`POST /management/v1/warehouses` (whoever makes it but the declaring identity, a stack with no caller included), `deactivate`, `activate`, `protection`, `managed-access/set`, `DELETE` and `release`
  (`changeable_warehouse`, `_set_warehouse_status`, `_to_delete`, each through `declared.admit_change`), on a project its `protection`, `policy/set`, `policy/delete`, `DELETE` and `release` (`administered_project`,
  `policies._project_whose_policy_changes`, `project_to_delete`, each through `declared.admit_change`), and its plain re-`POST`, which would re-assert an admin
  (refused before the create files what it announces, and again in `projects.establish`).
- **The declaring identity** (ADR 0235, [[XC-234]]). The rask operator's account holds `operator` on the estate root
  (`[user]` alone, declared by the chart's `operator.enabled`), which computes one verb per kind it declares
  (`can_declare_projects`, `_warehouses`, `_roles`, `_grants`), each asked on the root beside the object's own rung
  (`declared.declares`); it holds no rung beneath the root. `declared.admit_change` is the one admission of a change to
  an object that may be git's: marked, the holder of the verb passes; otherwise the object's own gate decides, and a
  caller it admits to a marked object is refused the lock's 403. The declaring identity changes only marked objects.
  On a project: `POST /management/v1/projects` with `managed_by: "git"` asks `can_declare_projects`, seeds no admin,
  inserts the row marked, answers a marked one as it stands, and refuses an unmarked one 409 code 2
  (`registries.NotDeclaredByGitError`, nothing changed and nothing announced) unless `adopt: true` (`projects.establish`
  with a `registries.Claim`); `GET` admits it on a marked project only; `POST .../release` clears the mark and keeps
  everything else. A protection write lands only while the party its caller was admitted under still owns the
  declaration (`set_protection(judged=)`, 409 otherwise). A warehouse's doors do the same under `can_declare_warehouses`
  (`WantedWarehouse.claim`; the row is inserted marked, and `warehouses.converge` judges the claim against the row it
  locks and marks one it adopts): the declared create seeds the project edge and the maintainers and no creator's
  grant, `GET` admits the identity on a marked warehouse only, status and protection writes carry `judged=`, and
  `POST .../release` clears the mark, also on a warehouse whose delete started and stopped
  (`warehouses.release`, refused 409 only while an attempt runs it), so its project's admin finishes that delete.
  A project's role carries the mark too (`rask.roles.managed_by`, revision 0024; `RoleCreateRequest.managed_by` and
  `adopt`, `can_declare_roles`): the declared create inserts the row marked, or claims the standing role of that name
  under its row's lock (`roles.claim_role`, answered 200 with its assignees, its description set to the create's,
  none included). A declared role belongs to a declared project: the gate refuses another 409 code 2, the role's write
  share-locks the project's row (`projects.hold_declared`), and the project's release, which writes that row first,
  refuses 409 naming the declared roles it holds. It holds only people and declared roles (`_assignee` 400; an adopt
  of a role holding an undeclared one 409 code 2; a release of a role a declared role holds 409 `holds`). The converge's `_release`, which runs only while the declaration names no
  declaring identity, releases every declared role in the transaction that releases the projects (`roles.release_declared`). And
  `_changeable_role` puts `assignees` and `owners` (PUT, DELETE), `description` (PUT), `DELETE` and `POST .../roles/{role_id}/release` behind
  `declared.admit_change`. `GET` admits the identity on a marked role only. Where a project's `admin` reaches a marked
  role, or filling one reaches its `security_admin` or `role_creator`, the permit asks `can_declare_grants` on the root in place of the project's `can_grant_*`; the
  self-elevation refusal and the last-administrator rule hold for the identity as for anyone. A role's `owner` is a
  stored relation that takes people only, never a role's assignees: an owner fills the role, so ownership reached through
  a role could be handed on by filling it. The create door writes it for the person who makes an undeclared role, the
  `owners` doors (`can_manage_owners`) give and take it, and it opens `can_manage_assignees` and `can_read` alone. The mark is judged on
  the role as read: an assignment is a tuple, written under no row lock. The identity's `DELETE` of a marked warehouse takes no `cascade`, `purge_bucket`
  or `force` (400 code 13), and of a marked project no `force`: it ends only what is empty and unprotected, and a
  marked warehouse whose trash holds a dropped object refuses it 409 naming them. Every create is judged against the
  row it locks (`warehouses.converge`), so one that read the warehouse before a mark or a release changes nothing; a
  warehouse deleted with its bytes kept comes back as git's only with `adopt`. A delete
  that keeps the bucket clears the mark on the kept row (`warehouses.mark_deleted`), so the project's admin can purge it
  or bring the warehouse back. The claim's rule is one function, `registries.judge_claim`.
  `services/catalog/tests/test_the_operator_declares_tenants_and_reads_no_data.py`.
- **Release on removal.** The operator releases an object at its release door when its resource is deleted under
  `deletionPolicy: Retain`. While the estate declaration names no declaring identity
  (`Declaration.names_declaring_identity`), nothing would ever release what that identity marked, so the tick's
  `_release` clears every mark (`projects.release_marked`, `warehouses.release_marked`, `roles.release_declared`, one
  transaction), keeping each object's data, records and doors.
- **The grant ledger** `rask.declared_grants` (`catalog.core.rows.DeclaredGrantRow`, one row per tuple and writer, keyed by its
  object, relation, grantee and `source`): an estate tuple the store lacks is recorded BEFORE it is written
  (`declaration.record_grant`), so a tuple never outlives its declaration unrecorded; one the store already holds is not
  recorded, so a grant made at a door is never taken. A recorded tuple git no longer asks for is revoked, then its row
  deleted. With FGA off no grant is converged. Revision 0026 handed the tick's rows on tenants' objects to the
  declaring identity (`source = 'identity'`), so the operator's resources own them.
- **The declaring identity's grants** (`catalog.api.declared_grants`, ADR 0235 §8): each row of the ledger names its
  writer in `source`, `converge` or `identity` (revision 0025), and each reads and removes only its own; `written`
  (revision 0027, the catalog's only `UPDATE` on the table) says whether that writer wrote the tuple. The grant
  gates (`grant_authority.authorize_grant`, `authorize_revoke`, and the members doors' `_admitted`) admit the holder of
  `can_declare_grants` on the root for a project, a tenant's warehouse or a namespace in one (`grant_authority.DECLARED_ON`; the estate's own warehouse and its names stay the catalog's), still
  under `refuse_self_elevation`; the door then asks `declares_grants` again and, for that caller, records every rung it
  asks for: one the store lacks, or holds only under a time box, is granted (`recorded_first`: record with `written` true, then tuple, the record this
  call made dropped where the write was refused), and one the store already holds is recorded with `written` false and
  left standing (`declared_grants.claimed`, [[LH-633]]: unrecorded, it was missing from `access/declared` and the
  operator asked for it on every recheck); it revokes only a tuple it wrote (`declared_grants.wrote`), and of a rung it
  found drops the record and leaves the tuple (`declared_grants.let_go`), so deleting a grant resource revokes the grant
  it wrote and no other. A declaration names no uuid, so its revoke on a namespace reaches the one that stands and every
  one dropped under the name that the ledger records the rung on (`access._declared_on`). `declaration.forget_grants_on` removes the identity's rows with a project's or a
  warehouse's row. Pinned by `tests/integration/test_the_catalog_converges_what_git_declares.py` (the ledger rule and
  the tick) and `services/catalog/tests/test_the_operator_declares_tenants_and_reads_no_data.py` (the doors, the
  refusals on data, vend and raw tuples, the last administrator).
- **The estate's own grants** ([[XC-011]]). The declaration carries `admins` (people:
  `auth.bootstrapAdmin`, which the chart renders there) and `roles` (`{relation, principal}`, a machine relation of the
  estate root held by one of the release's services: `lance.fgaEstateRoles`, maintenance's `reclaimer` and
  `reconciler`, and the operator's `operator` where `operator.enabled`); `catalog.services.declaration.Declaration`
  refuses a machine as an admin and a person or a non-machine relation as a role. An admin is `admin` on the estate root
  (`estate:rask`) and `owner` of the estate's own warehouse (`warehouse:lance_catalog`); a role is
  held on the root; `LANCE_FGA_MAINTAINERS` are `maintenance` on the estate's own warehouse, which has no record for
  `cascade_tuples` to be written with (`Declaration.tuples(root=..., estate_warehouse=...)`, `_Converger._wanted`).
  Both objects stand with no row. They go through the same ledger, so a fresh install's grants are each
  audited `access_tuple_write` as `system:declaration`, a tick as declared writes and audits nothing, and a changed
  `auth.bootstrapAdmin` revokes the old principal's two tuples and grants the new one's, each audited. Beyond the ledger,
  each machine role on those two objects held by one of the release's own accounts (`LANCE_OWN_ACCOUNTS`) that git does
  not declare is revoked (`_Converger._revoke_undeclared_own_roles`), recorded or not, since no door grants
  the release's accounts an estate role; one naming any other principal was made at a door and stands, except `operator`
  on the root, which git alone writes (`_revoke_undeclared_declaring_role`). No chart hook
  writes OpenFGA: only the catalog and the model hook hold a `rask-openfga` token.

Pinned by `tests/integration/test_the_catalog_converges_what_git_declares.py` (the real app, a real OpenFGA, moto, the
tick run on the app's loop as its timer runs it), `tests/chart/test_the_chart_declares_the_estate_the_catalog_converges.py`
(the render: the estate's admin and roles, and no tenant) and, live,
`tests/e2e-py/test_the_estate_is_what_git_declares.py` (every tenant resource Ready, its objects `managed_by: git`, the
tuples both declarations ask for held). `docs/OPERATORS.md` § 2 is the operator's procedure.

## Storage — what state lives where

| State | Store |
| --- | --- |
| table data + versions | Lance datasets on object storage (rustfs) |
| project registry, warehouse registry (each warehouse holding its bucket's claim), the declared-grant ledger | rows of `rask.projects`, `rask.warehouses` and `rask.declared_grants` in the catalog's database (`lakehouse.records.project_records.ProjectRow`, `lakehouse.records.warehouse_records.WarehouseRow`, `catalog.core.rows.DeclaredGrantRow`; revision 0005; their keys compare by code point, `COLLATE "C"`, revision 0006; the delete's attempt and lease, revision 0014; a create's claim, revision 0030; a create's hold on a warehouse's own row, revision 0031). Their races are the database's (ADR 0230 §1, §10): a warehouse's id and its bucket are unique, a row deleted with its bytes kept among them, and a create first holds the id's row before it touches the store: where no row holds the id or the bucket it files a claim on both, a row that does not stand (`deleted_at` set, `claim_attempt` and `claim_since` set together, the check `warehouses_claim`), and on a warehouse that stands or is kept deleted it holds that row (`held_by` and `held_since` set together, never on a claim nor on a row a delete has marked, the check `warehouses_held`), so of two creates naming either the second meets the first's and is refused 409 code 2, leaving no row, tuple or catalog row (`services/catalog/tests/test_writes_racing_on_a_project_or_warehouse_are_decided_by_the_database.py`); only the create whose attempt holds the row touches the store, so another create of the same warehouse is answered 409 code 14 before any store call and withdraws nothing, and sent again answers the warehouse once the holder has made it; a warehouse's delete is refused 409 code 14 while a create holds its row, so no purge frees the bucket for another project's warehouse between a revive's or re-POST's read of the row and its mark; every refusal the row decides is raised before the hold commits, and once it commits the create converges (the write clears the hold) or withdraws it; a hold is kept for a request's lease: past it the next create of the warehouse takes it over as its own (a claim's endpoint and git's claim the taker's), judging the bucket by its mark, the `catalog-owed-steps` timer withdraws it (deleting a claim, clearing a warehouse row's hold and nothing else), and a holder whose hold lapsed under it writes nothing and is answered 409 code 14, so a create stopped after its hold committed refuses its warehouse's delete for at most the lease and one tick; no reader of standing warehouses, `_bucket_held`, a policy's holding project or the release of git's marks counts a claim; a create holds its project's row `FOR SHARE` and a project's delete marks its row before it reads the warehouses naming it, so neither outruns the other; a warehouse's delete marks its row (`deleting_by`) before its first destructive step, every create refuses a marked row (409 code 14), and the delete's end acts only on the row it marked, a warehouse's delete that is refused or fails before its first step taking back the mark it set itself and leaving one an earlier attempt set; a project's or warehouse's mark lands only on the row its delete read, unchanged in `protected` and `managed_by`, and a marked row takes no status, protection or adoption write (`_updated` in both services answers 409 code 14); a create's grants are taken back by `catalog.services.granted_creates` (inside its transaction when the grant fails, under the id's advisory lock and only while no row of the id stands when the commit is refused), so no failed create takes back another's; every field change is one `UPDATE` of the fields it names, so a re-POST never reverts a concurrent deactivation or arming. A row is typed by its columns and checks, so none is unreadable. A test arranges a row with `tests/seeding.py` (`put_project`, `put_warehouse`). A table's or namespace's trash (dropped, deadline, the step a drop, undrop or release still owes) is columns of its own row in `rask.governed_objects`, beside its protection and, for a table, its location (`claimed_path`). |
| principals' offboarding records | rows of `rask.principals` in the catalog's database (`catalog.core.rows.PrincipalRow`): written once, never updated or deleted; the catalog's role holds `SELECT, INSERT` on the table and nothing more |
| a table's and a namespace's deletion protection and its trash | rows of `rask.governed_objects` in the catalog's database (`lakehouse.records.governed_objects.GovernedObjectRow`, revisions 0011 and 0012): one per object whose protection was ever armed, that a drop marked (an undrop returns it to a live object's), or that holds a hidden branch's row (`rask.hidden_branches`, its child under `ON DELETE CASCADE`), keyed by the uuid the catalog minted for it, `protected` and `protected_by` set together (a check). The arming door writes protection in the transaction that owes the event announcing it, the guards read it (one query for a cascade's subtree) and the object's ending deletes the row; no row is an unprotected, live object (ADR 0230 §13). The trash columns (`dropped_at`, `deadline`, `dropped_as`, `location`, `namespace_uuid`, `cascade`, `properties`, `residue`, `drop_id`, the owed step `owed_step`/`owed_by`/`owed_since`, `released_at`, `refusals`/`refused_at`/`refusal`) are written only by `catalog.services.trashing` and read through `lakehouse.records.trash`; maintenance holds `SELECT` on the table and nothing more |
| roles, data contracts, maintenance policies | rows of `rask.roles`, `rask.contracts` and `rask.maintenance_policies` in the catalog's database (`catalog.core.rows.RoleRow` and `ContractRow`; `lakehouse.records.maintenance_policies.PolicyRow`, the library's since maintenance reads it): each written only by the catalog's role, through its doors, which validate what they write, so no row is unreadable; maintenance's role reads the policies and writes only its own due list and cadence stamps (`rask.maintenance_due`, `rask.cadence_stamps`). A table's contract and policy and a namespace's policy are keyed by the object's uuid and ended with it (the policy by `catalog.services.object_endings`; the contract, the due row and stamps by their foreign key's cascade); a role delete revokes its grants before it removes its row, so a failure leaves a grant missing, never one too many. A role names its project by a foreign key, and the role and label doors hold the project's row while they write (`projects.require_held`), so a project deleted meanwhile answers them 404 |
| the events the catalog owes the bus | rows of `rask.events_owed` in the catalog's database (`lakehouse.events.owed_rows.EventOwedRow`, revision 0007; the one seam `catalog.services.events_owed`), one a control event, a lineage marker or a write's announcement (owed right after its Lance commit, `catalog.services.owed_lineage`), its `body` the signed envelope as published (text: a signature covers bytes). A door whose change is a row owes the event in that change's transaction (`catalog.services.owed_control`: `control.owe(session, event)`, then `control.send(owed)` once committed); every other door files it before its change (`Announcer.announcing`), so no door owes an event after its change, and neither does the erasure release's timer tick, which files the events of the refs it moves once it recorded its plan. The door publishes it once and marks it sent; the relay (`catalog.api.events_relay`, timer `catalog-events-relay`, `catalog.eventsRelay`) reads `owed` rows by state in `seq` order past a grace, publishes each under its `event_id`, marks it sent, refuses with its reason one the bus can never take or that does not verify as the catalog's own, and prunes sent rows after `sentRetentionDays`. An event owed with its change that cannot be signed (`ControlEventUnsignedError`, 503 code 17) or that its model refuses fails that change's transaction. One event id is one row, and a door or the relay publishes only the row's own body (`owed_publisher.publish_owed`; a door's lineage rows through `owed_publisher.OwedPublisher`, `app.state.owed_publisher`); the relay verifies a lineage row as the catalog's own signed event as it does a control row; a publish the stream refuses because it holds another event under the id (`MessageIdTakenError`) refuses that row and the pass goes on. The refused doors are `GET /management/v1/events-owed/refused`, `POST /management/v1/events-owed/{event_id}/retry` and `DELETE /management/v1/events-owed/{event_id}` (`can_read_parked_events`, `can_replay_parked_events` on the estate root). What the lineage lane carries is served back to a follower by the commit feed, `GET /management/v1/commit-events` (`catalog/api/v1/endpoints/commit_events.py`, ADR 0231): a page is one batched read of the `LINEAGE` stream by sequence (`Bus.read`: the end from the leader, the messages by `$JS.API.DIRECT.GET`), judged in one worker thread: the `table` and `namespace` filters first, then each event verified under the signature doors' rule (each verdict kept once a replica, `catalog.api.commit_feed_verdicts`) and served to a caller holding `can_get_metadata` on every table it names, or to the event-feed account (`can_read_event_feed` on the estate root), which alone is served an event naming no table or a dataset no table uuid identifies, a bus that does not answer, or none named, is 503 code 17 (the first counted on `catalog.commit_feed.unreadable`, alert `CatalogCommitFeedUnreadable`), and a page past the replica's seats (`catalog.commitFeed.maxConcurrentPages`, `catalog.api.load_shed.Seats`) is 429 with `Retry-After`, counted on `catalog.commit_feed.shed`. Signals: `catalog.events_owed.owed`, `.oldest_age`, `.refused`, `.oldest_intended_age`; alerts `CatalogEventsOwedAging`, `CatalogEventsRefused`, `CatalogEventsIntendedPastLease`, `CatalogEventsFilingDeletedUnread`. The relay's period is positive (`LANCE_EVENTS_RELAY_PERIOD_SECONDS`, 0 refused at start). A door settles the filings past their lease on its object before it files; on an id a row still `intended` holds, its write takes the row over (its filing, a lease of its own); its exit deletes only rows of its own filing whose send it never tried. A marker the catalog would send unsigned while it signs is sent directly and never filed (`UnsignedMarkerError`). The relay logs `events_relay_tick` only for a tick that acted. Only the catalog's role holds a grant on the table |
| provenance | rows of `rask.provenance` (one an announced commit: run, job, author, table, ref, incarnation, version, inputs as JSONB; `SELECT, INSERT`), `rask.provenance_links` (one a pair of tables, confirmed by a commit or a clone's registration, never deleted; `SELECT, INSERT, UPDATE`), `rask.provenance_declared` (one row a pair of tables a door declared before a commit, never deleted; `SELECT, INSERT`) and `rask.provenance_tables` (where each named table was last seen; `SELECT, INSERT, UPDATE`) in the catalog's database, revision 0008 (0009 makes the declarations one row a pair, indexed by input for erasure's walk; 0010 indexes `rask.provenance` by table and `recorded_at`, the commit reconcile's one read a table), the one seam `catalog.services.provenance` (ADR 0231). A commit's row and links are written with the event it owes, a commit having both or neither; a clone's links by its admission. An erasure's walk reads the links and the declarations together |
| a table's location, its data directories, its base record | a table's location (`claimed_path`, one row per place, none containing or beneath another) and the name step a door owes (`owed_step`) are columns of its `rask.governed_objects` row (`lakehouse.records.table_rows.TableRow`); each data directory it registered is a row of `rask.data_directories` (`DataDirectoryRow`); its base record, the foreign bases it may declare keyed by its location, is `rask.base_records` with `rask.base_entries` (`lakehouse.records.base_registry.BaseRecordRow`, `BaseEntryRow`) |
| hidden branches, clone endings, labels | rows of `rask.hidden_branches`, `rask.clone_endings`, `rask.label_definitions` and `rask.labels` (`catalog.core.rows.HiddenBranchRow`, `CloneEndingRow`, `LabelDefinitionRow`, `LabelRow`) |
| erasure obligations and their releases | rows of `rask.erasure_obligations` (kept past the table's end, as the record of a request) and `rask.erasure_releases` (`catalog.core.rows.ErasureObligationRow`, `ErasureReleaseRow`) |
| maintenance's due list, cadence stamps and each table's last pass | rows of `rask.maintenance_due`, `rask.cadence_stamps` and `rask.maintenance_outcomes` (`lakehouse.records.maintenance_due.DueRow`, `lakehouse.records.maintenance_policies.CadenceStampRow`, `lakehouse.records.maintenance_outcomes.OutcomeRow`: when the pass ran, whether it failed or declined, the step and the failure's class or why it declined, never a message, how many in a row failed, and when the last pass that removed anything ran, with its versions and bytes; revisions 0036, 0043 and 0047), maintenance's own, each deleted with its table's row; the catalog serves the last pass at the table's tasks door |
| the drift report's last count of each category | rows of `rask.drift_counts` (`maintenance.services.drift_counts.DriftCountRow`, revision 0048), maintenance's alone (`SELECT, INSERT, UPDATE`; the catalog holds no grant): a report writes the categories it checked and leaves the rest as they were (`reconcile._publish`), and every worker replica reads them once a minute into `maintenance.drift.items` (`tasks._export_drift`) |
| principals' profiles | rows of `rask.principal_profiles` (`catalog.core.rows.PrincipalProfileRow`, revision 0035): the name and email a principal's own verified token gave at `GET /management/v1/me`, at most once a quarter hour, and at once where the row lacks one the token gives, its kind derived from its idp id; read by `POST /management/v1/principals/search` (the text in the body, off every access log and span) for a caller who may grant somewhere (`door_gates.require_may_grant_somewhere`); and by `POST /management/v1/principals/names` (keys in the body), a name shown only where its key already is (owner, 2026-12-13): to the principal itself, the estate admin, a role's assignee to a caller holding `can_list_roles` on the role's project and a member to a caller holding `can_read_assignments` there, and whoever committed to a table (`rask.provenance.author`, index `provenance_by_author`, revision 0049) to a caller holding `can_read_data` on it (owner, 2026-12-26), every other key answered with no name; the offboarding door nulls the name and email in the transaction that records the deletion, both it and a sighting holding the principal's advisory lock (`principal_profiles.hold_principal`), and the search reads a principal holding a deletion record as having none |
| timer windows, idempotency keys | rows of `rask.timer_windows` and `rask.idempotency_keys` (`catalog.core.rows.TimerWindowRow`, `IdempotencyKeyRow`) |
| the records about a commit | rows of `rask.commit_authors`, `rask.commit_pending`, `rask.commit_marks` (revision 0037, `catalog.services.commit_rows`, the catalog's alone) and `rask.committed_files` (revision 0038, `lakehouse.records.committed_files`: the catalog inserts, maintenance reads and deletes) and the holds of a table's history in `rask.history_holds` (revision 0039, `lakehouse.records.history_holds`: the catalog and maintenance each take, renew and release their own), and each ref's commit turn in `rask.commit_turns` (revision 0040, `catalog.services.commit_turns`, the catalog's alone), each a child of its table's `rask.governed_objects` row under `ON DELETE CASCADE` (ADR 0230 §4, [[LH-639]]); maintenance keeps no copy. No record of the catalog's is on the object store: `control_prefixes` names only what the namespace backend and a distributed write keep there (`__manifest`, `_staging`) |
| authz | OpenFGA, on the platform's Postgres (the `postgres` fixture in development) |

The catalog's governance records are rows of its own Postgres database (`catalog`, schema `rask`, ADR 0230, #859): each
kind moved in its own change, its object-store code, repairer and tests deleted in that change (no dual path), the
records about a commit last (the row above). The pool is the library's,
`lakehouse.database`, since the catalog and maintenance both open one, each as its own base role and application name
(each new connection reads the role's `username` and `password` from `RASK_DATABASE_CREDENTIALS_DIR`); the schema is the
catalog's: `catalog.core.rows` (the SQLModel tables), `catalog.core.schema` and `catalog.migrations` (Alembic, revisions
`r<NNNN>_<what>.py`, grants in the revision that makes the table, no downgrades). A pass reads the policy governing its
table in one query from its own thread through `Database.read_blocking`, which runs the read on the pool's loop; a
database that does not answer decides nothing, and the pass is tried again. A door reaches the database only through `Database.reading()` /
`writing()`: one transaction on one pooled connection a request path, passed down to every query, committed before the
door announces and before it answers; a second open in the same context is refused (`SecondTransactionError`, 500),
and a database that gives no connection or does not answer is 503 code 17. A query that can race states its outcome
(`ON CONFLICT`), never a generic catch of a unique violation. A table's commit does not move: the manifest's
put-if-absent stays its commit point (ADR 0230 §3), and that conditional-put primitive is proven live by the
`cas`-marker e2e suite `test_object_store_cas_e2e.py`: a conditional PUT's pre-flight, one key contended 8-way, and
Lance's own manifest commits contended 8-way.

A revision is expand/contract (ADR 0230 §11, amended for XC-243). The release's migration Job (`python -m catalog.schema
migrate`) and the Deployments are applied together, and the previous release's pods keep serving against the new schema
until they are replaced (`maxUnavailable: 0`; a pod checks the revision only at boot), so a revision keeps the previous
image correct: a new column nullable or defaulted for one release, nothing it reads or writes dropped, renamed or
retyped, no key its `ON CONFLICT` or reads rely on changed, a new value of a closed set (`CHECK`, a `Literal` a row is
read into) taught to readers a release before a writer writes it, and each contract step one release later. **A contract
step raises the schema's floor**: the revision file declares `serves_from = "<oldest image head still right>"` (none for
an expand-only revision), which the migration writes to `rask.schema_floor` in the same transaction
(`catalog.core.schema.record_floor`). A starting pod and the migration Job accept a schema ahead of their image when the
floor is a revision of the image's own chain (`catalog.core.schema._judge`), so a restarted previous-image pod and a
rollback to an image at or above the floor start when that image carries revision `0033` or later (an older image has
no floor code and refuses every schema ahead of it); one below the floor refuses, naming it. `make schema-compat`
(`.dagger/schema_compat.go`) runs the previous release's image (the commit `deploy/upgrade-from.yaml` pins) through its
own lifecycle e2e against this tree's schema, and restarts it. It fails only a revision that breaks what that module
drives (namespace and table create, insert, read, update, tag, drop, authentication off); its restart has only taken
the refusal branch (the pinned image predates the floor). `make upgrade-from-previous` (`.dagger/upgrade_from_previous.go`,
`scripts/upgrade_from_previous.sh`, client `tests/e2e-py/upgrade_from_previous.py`, not collected by pytest) installs
the pinned release on an empty k3s with auth on, seeds through its doors (versions, a tag, the trash, a role and its
assignee, direct grants, a label, a contract, provenance), upgrades with `helm upgrade --reset-values --wait
--wait-for-jobs` while the maintenance worker's rollout is paused before it and the catalog's at its first new pod
(catalog at 2 replicas: two old pods and one new serve together; only old maintenance pods run, since an audit firing
goes to any replica). Through one catalog pod of each image it drives reads, an insert, a grant, a commit naming its run
and input, and (new pod) an undrop and a drop, each read back through the other pod: grants compared holder by holder,
the commit at the provenance and upstream doors. It keeps an old maintenance pod's audit on the new schema, and fails on
any ERROR line or record-not-written event (`event_not_owed`, `provenance_not_recorded`, …) in a held pod's log since the
Job, because an old pod's commit answers 2xx when its rows were refused. Then it verifies through new pods alone (undrop
included, the estate declaration's tuples held) and compares both later audits with the one after the seed. It does not
see a value a new pod holds only inside its own door (`0032`'s `judge`), nor what a door it does not drive, the converge
or a timer writes; 10 m 4 s warm on aarch64. Both lanes report a break after the push, since rows go
to `main` without waiting for CI. A revision that moves or rewrites rows ships a
test that starts from a database populated at the revision before it, which nothing but review enforces: the test calls
`postgres.database_at(postgres_database, "<before>")` (`tests.postgres_server.PostgresServer`: the schema emptied, the
database the migrator's, the revisions applied up to `<before>`), writes its rows there as the superuser, then
`postgres.migrate_to(postgres_database, "<revision>")`, which applies exactly the one revision it proves; both go
through `catalog.core.schema.upgrade`, the Job's own path. It names both revisions literally and keeps them for good
(`services/catalog/tests/test_revision_0026_passes_each_tenants_converged_grant_to_the_declaring_identity.py`). The
amendment lists every revision that touches rows and why each is tested or owed no test.

**A restore is one point for four stores** (`docs/runbooks/RUNBOOK-restore.md`, ADR 0228 as amended): both databases
and every bucket taken inside the read-only window, after every credential vended before it expired (a maintain-tier
session can delete until then), so any instant of the window is the same state. A store taken at another time is a
degraded restore, never a restore point: an older one leaves rows naming bytes that are gone, a newer one carries the
commit reconcile's marks (`rask.commit_marks`, which a pass drops where one stands above a ref's head) past commits the databases never recorded, which are then never announced and
answer 404 at the provenance door. The roles come from the platform's provisioning and never from a dump, then a forced
new database credential for every consumer and a rollout of every pod. A commit's run id and envelope id are derived
from its transaction's uuid as well as its version (`catalog.core.commit_ids`), so a commit that takes a discarded
commit's version number after a restore is announced under an id of its own. In production the steps are the
platform's tooling (`pg_dump`/`pg_restore` against `postgres.externalHost` as its DBA, a copy of every bucket with its
tags by the store's administrator, accepted by a read-back equal by key, size, SHA-256 and object tags).
`scripts/estate_backup.sh` is their development and lane form, refusing any cluster but the development fixtures'
(`pg_dump`/`pg_restore` per database in the fixture's pod as its superuser; per bucket `aws s3 sync` out, an empty or
replaced bucket and `aws s3 cp` in, tags of the bucket and its objects, the read-back, as the fixture store's root).
`make backup-restore` (`.dagger/backup_restore.go`, `scripts/backup_restore.sh`, client
`tests/e2e-py/backup_restore.py`, not collected by pytest) proves the logical form: it seeds the upgrade lane's estate on
this tree, backs it up, writes more, replaces both fixtures with empty ones, restores, and requires the seeded estate
exactly, the post-backup writes gone, the discarded and the new commit at one version announced under two ids, the
declaration's tuples held, writes working, no new audit finding and no ERROR in a restored pod's log. A point-in-time
restore of the server and a store snapshot are not drilled.

## Lifecycle

Reclamation, scheduling and the GC design live in `services/maintenance` itself — read
`services/maintenance/src/maintenance/services/{queue,queue_wire,queue_worker,queue_sampler,tasks,table_pass,orphan_check,orphans,expiry,arrival,store_events,committed_files,due,plan,trash_task,audit,purge,reconcile,index_health}.py`
and ADR 0198 with its amendments — plus `packages/lakehouse/src/lakehouse/records/clone_sources.py`, the tag a
registered shallow clone holds on the source version it reads (ADR 0198 §1), which lives in the `lakehouse` library
beside `base_registry`, whose `forget_base_record` releases that tag wherever a clone's base record is forgotten
(`trash.end` included), and `base_refs.py`, the one spelling rule every reader comparing two locations asks. Read them
before changing anything a table's pass, a table's orphan check, the audit, the scan or the reconciler touches. The
per-table/namespace/project POLICY that governs a table's pass is
`catalog.schemas.PolicyRequest` (retention, retain_versions, compact_enabled, interval, target rows),
resolved **winner-takes-all** — the table's own record shadows the nearest namespace's which shadows the
project record, and the winner supplies EVERY field. Whatever it says, a version is kept until every credential vended
while it was current has expired (`vending.ttlSeconds`, `lakehouse.lancekit.versions`). Maintenance matches a table and its ancestor namespaces by the
uuids `__manifest` and the table rows record (`maintenance.services.naming.policy_owners`, the row read by
`naming.row_at`); a table whose uuid, or
an ancestor's, cannot be read is refused (gate `unidentified`), never maintained under the defaults, since the record it
cannot find may be a legal hold. Every reader of a setting reads it through
`lakehouse.records.maintenance_policies.PolicySettings` (the door's types, so `"false"` reads false). A policy is a row only
the catalog's role writes, each validated by its door, so none is unreadable, and the project whose policy may govern the
table is its bucket's warehouse's, read in the same query (`lakehouse.records.maintenance_policies.governing_policy`); a
policy read the database did not answer decides nothing and is retried after `retrySeconds`. Any surface showing an effective policy must say
which record won; an inherited value rendered identically to a set one is how nobody can tell what is
governing their data. The project-scoped surface is the console's project page, `frontend/console/src/routes/projects/[project]/+page.svelte`, § Maintenance.

- Creates are top-down: parent must EXIST (registry), gated on the parent's `can_*`.
- Deletes are bottom-up: a container refuses **409, naming its contents**, a warehouse's restorable trash
  (`TrashRecord.is_restorable`) among them; `cascade` is explicit;
  warehouse delete gates on the PROJECT's `can_administer`; bucket purge is a **separate opt-in**;
  project delete has **no cascade at all**.
- **A table its bucket lost is deleted with the warehouse from the catalog's own records.** The delete asks the store with
  one listing whether the bucket exists (`warehouses.bucket_is_missing`: only `NoSuchBucket` counts, an outage or a refusal
  raises), and again right after its mark. One plan (`endpoints.warehouses._plan_the_delete`) serves a missing bucket, a
  bucket made again empty and an ordinary one: it reads the index through a connection opened afresh, and
  `warehouse_removal.lost_tables` names each table row the index does not. A plain delete is refused 409 naming them, or
  only the namespaces the index lists when there are any; a cascade ends each under its own `deregister` step (`end_lost_table`), and `_require_no_table_left` asks the rows again in
  the transaction that ends the warehouse's row. A row that owes a step is neither named nor ended: the `catalog-owed-steps`
  timer (`api/name_steps.py`) ends it once the warehouse is deleted. A clone outside refuses only a purge of a bucket that
  exists. An empty lost namespace is known by its uuid only (`object_grants.namespaces_beneath`).
- **What a stopped request left in a missing bucket is still settled.** The relay, a door's own takeover and the timer read a
  name through `Resolver.unless_bucket_missing`: once the store itself says the bucket does not exist, a filed end (a drop, a
  deregister, a tag's or branch's delete) is judged landed and a filed create or change not. `Unregistered` asks the table's
  row alone, in every bucket. An outage or a refusal still raises.
- **A cascade revokes a grant only once its object is gone** ([[LH-495]]). The warehouse door's `?cascade=true` first
  enumerates every namespace directly under the warehouse's name, with its subtree, and holds it to its protection
  (`force` turns those locks as it turns the warehouse's), and selects its own trash (`warehouses.trash_owned_by`: every
  trashed row whose `dropped_as` begins with the warehouse's id, `trash.under`, so a sibling's on a shared bucket is never
  among them), so a refusal changes nothing. It ends that trash FIRST, so a re-issue selects the same rows: each trashed
  object's grants, policy and base record, its row (which holds a table's location and data directories) last. Then, one namespace at a time, it detaches every table with `deregister_table` (the bytes stay
  unless `purge_bucket`, and only a purge forgets the base record), drops the namespaces deepest first (the `dir` drop
  is Restrict whatever `behavior` says), and only then ends what each object held, children first, through
  `object_grants.end_removed_subtree`: its control-root records, then its policy and contract rows, then its grants. The grants go last because the
  `child` edge each object left on its parent is what finds it again: a re-issue lists only what still stands, so the
  walk follows the edges as well as the catalog's listing. Of the tables only an edge names, it ends one that has no row
  and one whose row owes its `deregister`, which an earlier failed attempt left. Any other table with a row stays as it is
  (`objects.staying_among`, one query): a create or a rename may be at work on it. An
  object the trash keeps stays too, with its records and grants: for its undrop, or, for a table a destroying drop left to the purge, until its release and end. Of the tables it listed it ends only
  those it removed itself, each under its own mark on the table's row ([[LH-586]], "A cascade removes each table as that door does"
  above): one a rename carried out before its turn keeps its grants. The namespace door's destroyed cascade
  (`catalog.services.namespace_subtrees.destroy_subtree`, a generator) announces each table on `lineage.events.v1` as it goes and ends the subtree through the same
  walk, as do its Restrict, Skip and Overwrite paths. A part-way failure answers 503 `PartiallyAppliedError` naming
  `namespaces_dropped` (nested ones included), `tables_removed`, `trash_ended` and `tuples_revoked`, which counts each
  revoke as it lands and a partly revoked object's removed tuples through `fga_writes.RevokeInterruptedError`; re-issuing the call
  finishes it. A guard's refusal (a spec error answered 4xx, `endpoints.warehouses._a_refusal`) raised before any step
  landed answers as itself and takes back the mark its delete set, since a guard refuses before its step writes; a store's or OpenFGA's failure is partial even
  with nothing counted, since the step it stopped may have landed ([[LH-572]]). A destroyed table's base record is keyed by its location, which nothing names once the table is gone, so a
  failure between its drop and the record's release leaves it; the table's row, keyed by its uuid, stays marked
  residue until the purge ends it, and a warehouse delete's table that stopped owing its deregister is settled by the
  catalog's timer.
  Pinned by `tests/integration/test_a_warehouse_cascade_revokes_a_grant_only_once_its_object_is_gone.py`,
  `tests/integration/test_a_namespace_cascade_revokes_a_grant_only_once_its_object_is_gone.py` and
  `services/catalog/tests/test_a_warehouse_delete_ends_only_its_own_trash.py`.
- **`force=true` overrides the `protected` flag and NOTHING else** — the FGA gate runs first and
  identically with or without it. Test both delete doors for force-without-authz.
- **Recoverable drops are OPT-IN (#75).** With `LANCE_TRASH_GRACE_DAYS` > 0 (default 0/OFF, because a
  grace period changes what `drop_table` means for every caller) a drop marks the table's row in `rask.governed_objects`
  dropped and DEREGISTERS it: THE MARK IS THE DROP (ADR 0230 §1). One statement marks the row where it is not dropped
  already, no protection guards it and no other request fences it (`catalog.services.trashing.mark_dropped`), in the transaction that owes the
  drop's event, and owes the detach on the row (`owed_step`, `owed_by`, `owed_since`); the detach follows, then a
  confirm (`trashing.confirm_drops`). A drop is completed, never undone: a request that fails after its mark hands its
  step to the catalog at once (`trashing.leave_to_the_catalog`), and a step a stopped request left owed is settled by the
  catalog's timer `catalog-owed-steps` (`catalog.api.owed_steps.tick`, every 30 s) once it is older than the lease (15 min): a drop's detach is completed, an undrop finished where the object
  resolves to its uuid again and the door's own question admits it there, left owed where nobody answers the question,
  and withdrawn, the object detached again, everywhere else, a release withdrawn. A request detaches by name only while
  it holds its step (`trashing.step_held_for`, `retirement.STEP_HELD`, the lease less a minute): past that it answers
  409 code 14 and the catalog completes the drop, since the name may name another object by then. The tick ends the row
  of a destroyed table whose location holds only a declaration's marker (a drop that could
  not empty it hands it over, `retirement.destroy_held`), and leaves an emptied
  one for the purge. A namespace's drop waits while everything standing in it is owed a drop of its own, and is
  withdrawn, announced as `namespace_undropped`, where an object no drop marked stands in it; what that cascade had
  detached stays in the trash, each restored by its own undrop. A step that cannot settle moves behind the others
  (`trashing.keep_owed`). A namespace's undrop restores the rows of its own cascade, by root and drop id
  (`trash.of_cascade`), never an earlier cascade's leftovers under the same root. Arming protection on an object a drop
  has marked answers 409 code 14 (`protections.arm`, one statement). Pinned by
  `services/catalog/tests/test_a_recoverable_drop_and_its_undrop.py` and
  `services/catalog/tests/test_a_door_that_stopped_after_its_change_is_announced_by_the_relay.py`.
  `POST /management/v1/table/{id}/undrop` re-registers from the row;
  `GET /management/v1/table/{id}/tasks` shows the pending deadline (§2.4 per-object task visibility), beside the table's
  last maintenance pass (`rask.maintenance_outcomes`). `purge=true` is the explicit
  opt-out — a caller who means "destroy the bytes, no undrop" says so, and maintenance's task deletes them. A recoverable drop **does not revoke
  the table's FGA tuples**: the owner is the one person who needs to undrop it, and revoking made
  undrop unreachable for exactly that caller (found by driving the deployed catalog — the unit tests
  run FGA off). So the grant listings show them marked `trashed`, and `access/revoke` reaches a trashed object by the
  name nothing stands under (`Resolver.dropped_to_revoke_on`), the declaring identity's whatever stands. **The deadline ends the recovery** ([[LH-228]], ADR 0146): past `expires_at` both undrops refuse
  409, and maintenance asks the catalog's release door for the object (`POST /management/v1/trash/{kind}/{uuid}/release`,
  `maintenance.services.trash_release`, ungated by the drift report and by `trashPurge`), which revokes the object's
  tuples, announces a `grant_revoked` per principal (origin `trash_expired`) and stamps the row `released_at`. An undrop
  and a release each claim the row in one statement on the database's clock (`trashing.claim_undrop`,
  `trashing.claim_release`), act, and confirm, so of the two racing at the deadline exactly one acts. The trashed
  object's own task asks it, held by a schedule until the deadline (`maintenance.services.trash_task`, queued by the
  drop's announcement), and every audit and scan asks it for any object its task has not released
  (`trash.due_for_release`, least refused first); one whose object stands again
  (`purge.still_registered`) or whose location lies under no root that step read keeps its grants. The bytes wait for
  the purge. A recoverable drop answers `DropTableResponse.transaction_id` as `<table id>$<its uuid>`, and a
  recoverable cascade `DropNamespaceResponse.transaction_id` with one such id per table it detached; DescribeTransaction
  answers one from the row (`Queued` inside the window, `Running` past it), asked on the trashed table's own
  grants (`Resolver.trashed_as_transaction`). **The grace period is per warehouse**: `POST /management/v1/warehouses`'
  `delete_profile` (`{"mode": "hard"}`, `{"mode": "soft", "grace_days": n}`, or `{"mode": "estate"}` to clear it; kept
  as `delete_mode`/`trash_grace_days` on the record, carried forward by a re-POST naming none) decides a drop of any name in it (its first segment), else
  `LANCE_TRASH_GRACE_DAYS`, which the estate's own warehouse always takes (`warehouses.grace_days_under`, read at the drop and stamped on the row as its deadline). A warehouse answers the outcome as `effective_delete_profile`, by the same rule. Pinned by
  `tests/integration/test_a_drop_is_kept_as_its_warehouse_says_until_its_deadline_releases_it.py`. `undrop` re-registers with a
  **RELATIVE** location: `register_table` refuses the absolute URI `describe_table` had just reported and keeps a
  relative one as the literal key it is given, so the undrop passes the key the recorded URL decodes to under the
  connection's root (`catalog.core.table_objects.relative_location`, [[LH-517]]), where a registered `räksmörgås`'s
  bytes are. **A trashed object's row is keyed by its uuid** ([[LH-525]], ADR 0173 §9): the name is free the moment
  its object is dropped, so a table or namespace created there is another uuid and nothing blocks the create. The
  undrop and tasks doors stay addressed by name: `trash.named` finds every row dropped under it, `?uuid=` names
  one, and the router asks the door's rung on each candidate (`decisions.require_trashed`), so a door acts only on,
  and lists only, what its caller holds a grant on. Several candidates answer the undrop 409 (code 19) listing each
  uuid and deadline; a live object of another uuid holding the name answers 409 too. A caller who lost the name finds
  the drop on `GET /management/v1/warehouses/{id}/trash` ([[LH-556]]): the route asks `can_get_metadata` on the
  warehouse, its candidates are `warehouses.trash_owned_by`'s, each is judged on its own uuid
  (`visible_pages.judged_rows`), `?namespace=` keeps what was dropped beneath a name, and it pages on name then uuid
  (`trash_doors.ListingKey`); every trash door answers `trash_doors.entry`, `expired` read by `TrashRecord.past_deadline`. A trashed object's row is read as a `lakehouse.records.trash.TrashRecord` (`trash.record`) carrying the database's clock it was read at (`read_at`), which `past_deadline` judges by, so the catalog's replicas and maintenance agree on which side of a deadline a drop is; every change to a row is `catalog.services.trashing`'s.
  Pinned by `services/catalog/tests/test_a_warehouses_trash_lists_what_its_caller_may_see.py`. The row keeps
  `namespace_uuid` (its namespace's at the drop) and, when a cascade marked it, `cascade` (the dropped namespace's
  uuid). A new table's claim never takes a location the trash keeps for its name's dropped table: the trashed
  table's row still holds it (`LocationHeldError`). The purge judges a table record live by its location and a namespace record by its
  uuid, never by its name, so it reclaims a trashed table while a table created since under the name stands. Pinned
  by `services/catalog/tests/test_an_undrop_restores_the_trashed_table_its_caller_names.py` and
  `tests/integration/test_maintenance_finds_a_table_under_the_spelling_the_catalog_records.py`. A table's pass never
  touches a trashed table (`table_pass.run_table_pass` ends on `trash.keeps`, and the expiry reads it again once it holds the table's history fence, `expiry._dropped_since`; the drop door takes no fence, so a drop after that read is followed by one cleanup under the table's own policy); within maintenance the daily scan's
  purge deletes the bytes of a drop past its deadline, opt-in (`trashPurge`, off in the chart) and gated on that scan's own drift report (`purge.report_is_clean`),
  and `trashPurgeDryRun` reports what it would purge (`would_purge`); a destroying drop's bytes (a residue row) are deleted by that table's own trash task, under neither gate.
  Time-travel does not replace it: it does not survive `drop_table`.
  **The CASCADE is recoverable too (#96)**: with a grace period, `drop_namespace(cascade)` never
  issues the destructive native call — a trashed row pointing at bytes that call deleted would be
  a lie — and instead marks every object of the subtree in one transaction (one `kind`-tagged row each, one shared
  deadline, a descendant protected or dropped since the door's check refusing it with nothing changed), then DETACHES
  the subtree (every table deregistered, namespaces emptied deepest-first then dropped; tuples KEPT, the same #75 rule)
  and confirms (`namespace_subtrees`). `POST /management/v1/namespace/{id}/undrop` is the PLURAL undrop: it restores the
  rows one cascade marked (`trash.of_cascade`: `cascade` equal to the chosen namespace's uuid), each claimed for the undrop, rebuilding every namespace
  shallowest-first and re-registering every table (relative-location form), resumable (an
  object already there is recovered under the uuid it was dropped with, and refused 409 under another);
  `GET /management/v1/namespace/{id}/tasks` shows the subtree's deadline; `purge=true` is the same explicit
  opt-out. A RESTRICT drop and an Overwrite are not recorded; while the trash holds an object an undrop would restore
  into the namespace, each, and a destroying cascade, is refused 409 `HeldInTrashError` (`holds` naming them) unless the caller holds
  `can_skip_recovery_window` on it. Declared-only tables (no recorded location) are skipped by undrop with a warning: no bytes
  were lost.
- **Protection covers EVERY rung since #73** (2026-08-04): warehouses/projects carry `protected` on
  their rows. A warehouse's is set and cleared through `POST /management/v1/warehouses/{warehouse_id}/protection`
  on its project's `can_administer`, a denial answered the missing warehouse's 404, and recorded beside `protected_by`;
  the create door applies a `protected` it names and carries it forward when it names none ([[LH-548]],
  `services/catalog/tests/test_a_warehouses_protection_is_set_and_cleared_by_its_project_admin.py`). A project's is set
  and cleared through `POST /management/v1/projects/{project_id}/protection` on the project's own `can_administer`, the
  gate its delete shares (`administered_project`), a denial answered the missing project's 404; its reads answer
  `protected` and `protected_by`, and a re-POST of the create carries it forward ([[LH-549]],
  `services/catalog/tests/test_a_project_is_protected_and_retired_by_its_admins.py`). Both registries apply one
  rule, `catalog.services.registries.protection_values`: arming an armed row keeps its armer, and clearing removes both fields.
  Tables/namespaces carry it as **columns of their own row in the catalog's database** (`rask.governed_objects`, keyed
  by the uuid the catalog minted for the object: `protected` and `protected_by`; `lakehouse.records.governed_objects.GovernedObjectRow`,
  revision 0011, `catalog.services.protections`, ADR 0230 §1) gating drop/deregister/rename
  (table) and drop (namespace), and no write of rows: an overwrite, a delete and a merge ask nothing of it (ADR 0221). It guards no history reclaim (ADR 0150, [[LH-300]]): `version/delete`, `tags/delete`,
  `branches/delete` and `maintenance/run` are governed by authorization alone, since deleting a tag or a branch is what
  makes its versions reclaimable, and a version that must survive is tagged
  (`tests/integration/test_protection_guards_deletion_not_history_reclaim.py`). The row is
  deliberately NOT schema metadata, so unprotect is never reachable through the properties door,
  toggling never creates a table version, and the guard answers even for a corrupted dataset. An object with no row is
  unprotected, and nothing was migrated into the table (ADR 0230 §13). Each arm names its caller as the armer the
  read answers (a warehouse's and a project's row keeps its first armer, `registries.protection_values`), and the arming or clearing commits with
  its announcement, owed in the same transaction (ADR 0230 §7). A cascade reads its whole subtree's protection in one
  query (`hierarchy.require_descendants_unprotected`), and an object's ending deletes its row
  (`catalog.services.object_endings`). Set
  via `POST /management/v1/table/{id}/protection` / `/management/v1/namespace/{id}/protection`,
  owner-gated (`protection` maps to `can_set_protection`, the owner rung under its own audit name, in
  `OWNER_SUFFIX_RELATION`; the `GET` at the same path asks `can_get_metadata`, as the search that answers `protected`
  does, so the trail never records a read as an arming: `_READ_AT_A_SET_DOOR`). A route suffix no rung map declares is REFUSED for every caller rather
  than defaulted to a rung — `InternalError` (code 18, 500), audited and logged at ERROR with the path,
  because only a route shipped without its rung reaches it — so a new door ships with its entry in
  `OWNER_SUFFIX_RELATION` or `WRITER_SUFFIX_RELATION` (or a trailing word in
  `read_actions.META_READ_ACTIONS`/`DATA_READ_ACTIONS`, which the read-only window judges by too) —
  `services/catalog/tests/test_an_undeclared_door_is_refused.py` walks every mounted route and fails
  on one that has none. **Every record kept for a table or namespace is keyed by its uuid** ([[LH-523]],
  ADR 0173 §8): in the catalog's database its protection and maintenance policy, which
  `catalog.services.object_endings` ends with the rest, and its data contract, labels, maintenance's due row and its cadence stamps
  (`rask.maintenance_due`, `rask.cadence_stamps`), which its row's delete deletes, a write of either racing that delete
  writing nothing (`governed_objects.written_while_it_stands`); an erasure obligation and its release (each naming
  `uuid`/`table_uuid`); a table's commit authors, filings, marks, committed files, history holds and commit turns, which
  its row's delete deletes (a take after it fails the foreign key: `HistoryEndedError`, `CommitTurnBusyError`); nothing
  is kept for an object on the control root. A door resolves the uuid from the name it is addressed by
  as the request resolved it (`ResolvedTable.require_uuid`, `objects.identify_namespace`; a deliberate fresh read is
  `objects.standing`) and refuses `InternalError` for an object that records none,
  never reading it as unprotected. A rename moves no record and no grant (only, into another namespace, its parent
  edge), and its row changes only the name it holds: the row and its data directories are keyed by the uuid; a table created later under a dropped name holds a new uuid and inherits nothing,
  even where an ending was lost. Every door that ends an object (drop, deregister, a cascade, the trash purge) ends that
  list through `catalog.services.object_endings`, under the uuids it read before the object went. The hold, due,
  erasure and project-policy listings name each table as it is named now (`table_claims.names_now`: the name the
  row of the record's uuid holds, while that row is not dropped and holds the record's location; one read of the
  database however many records) and filter it under that name; a record whose table is gone
  names no table and is listed to no one, since the name it kept may belong to a new table now. A door resolves its
  table once and opens the location it resolved (`table_claims.DoorTable`), so a uuid and a location never come
  from two resolutions. Pinned by
  `tests/integration/test_a_rename_carries_what_the_table_holds.py`.
  A destructive CASCADE removes its children itself, bottom-up, and none of them reaches a door of its own;
  `drop_namespace` therefore enumerates `catalog.services.namespace_subtrees.collect_descendants` whenever `behavior=cascade`
  (with FGA on or off) and protection-checks EVERY enumerated id before anything
  drops, refusing 409 and NAMING the protected descendant; `force` turns the subtree lock exactly
  as at the named rung. A destroying cascade deletes each removed object's row with the rest of what it holds; a
  recoverable one's mark keeps each protection it overrode under `force`, so an undrop
  restores the subtree as protected as it was (each row is keyed by its object's uuid, which no later object holds, [[LH-523]]). Each child is marked in the trash with the cascade (#96) — see the
  recoverable-drops bullet.
- **NO EXISTENCE ORACLE on destructive doors (audit #4).** `delete_warehouse`, `delete_project` and
  `_set_warehouse_status` all collapse `PermissionDenied` into the missing object's not-found
  (`catalog.core.not_found`: `ProjectNotFoundError`, `WarehouseNotFoundError`, `RoleNotFoundError`, each the spec's
  `NamespaceNotFound`, 404 code 1, ADR 0226 §2), so "not yours" and "does
  not exist" are byte-identical and the door cannot enumerate ids. CREATE doors deliberately do the
  opposite (`require_project_exists` 404s naming `POST /management/v1/projects`) because that 404 is a fix the
  caller needs. Class rule, not a per-endpoint judgement call. **A refusal over a held location names no holder**
  ([[LH-436]]): the holder is a table the caller may hold no grant on, so a register at a held location answers
  the overlap judge's own sentence (`table_bases.occupied_location_refusal`), and the undrop, rename, destructive
  drop and data-directory refusals say "another table". Each logs the holder at WARNING for the operator.
- **A purge empties a bucket only one warehouse names.** A bucket backs one warehouse, by the registry's unique
  constraint (ADR 0230 §1), so no sibling shares what a purge deletes, and `?purge_bucket=true` refuses the reserved
  platform buckets before the cascade.
- Anything making a DESTRUCTIVE decision reads strictly, and only enumeration reads tolerantly ([[LH-572]]). The trash
  is rows of the catalog's database, shaped by its columns and checks (revision 0012), so no trashed object is
  unreadable, and a read the database does not answer raises (503 code 17) and decides nothing. A record on the control
  root you cannot read may be the one the decision is about. Every such refusal tells
  an outage from a record (`lakehouse.problems.outage.store_refusal`): a store that did not answer is 503 code 17, which a retry
  may clear; a record that is there and cannot be read as one is 500 code 18, which only writing it again clears.
- `deactivate` = offboarding step one (quarantine; every operation on a name whose first segment is the warehouse is 403, but a revoke).
- Maintenance lives in **`services/maintenance`** and DECIDES; it rewrites no data (ADR 0162, [[LH-467]]). It runs
  version expiry (`cleanup_old_versions`, tags EXEMPT), trash purge, each table's orphan check and cross-store reconcile, and
  writes the DUE LIST: one record per table that needs compacting or an index optimize, a row of
  `rask.maintenance_due` in the catalog's database (`lakehouse.records.maintenance_due`), deleted with its table's row. The catalog lists the records on `GET /management/v1/maintenance/due` to
  a caller holding `can_maintain`; the list is advisory. Each record carries `jobs`, Lance's own job format
  (`lance-table-maintenance`'s `{table, operation, options}`) in the order Lance needs ([[LH-632]],
  `maintenance.services.due.due_jobs`): the due indices' `optimize_indices` (with `num_indices_to_merge` where segments
  must merge), then `compact`, then an `optimize_indices` of each index a compaction leaves behind
  (`LEFT_BEHIND_BY_COMPACTION`: ZoneMap, BloomFilter, RTree, Fm, Json), never a cleanup. The contract a backend follows is
  `docs/MAINTENANCE-JOBS.md`; `make maintain-due` is the by-hand backend. **Maintenance is driven by commits** (ADR 0198 and its
  2026-11-09 amendment): a table is passed when it changes or its time comes, never on a whole-estate clock. Its work is tasks on a NATS JetStream
  work queue (`maintenance.services.queue`): one per subject on `MAINTENANCE_TASKS` (`maintenance.task.<kind>.<uuid>`; a
  guarded publish, `Nats-Expected-Last-Subject-Sequence: 0`, refuses a second while one is queued or in flight), and its
  times are NATS message schedules on `MAINTENANCE_SCHEDULES`. The worker (`python -m maintenance.worker`) is
  maintenance's only process, in a Deployment of its own (`-maintenance-worker`, two replicas, RollingUpdate,
  `chart/templates/maintenance.yaml`), and serves nothing but its probes. Every worker replica runs a pull worker on the
  chart's durable consumers, binding to them and creating none, as its own bus user (`maintenance-worker`) through
  nats-py, so a running task tells the bus it is still in progress and a held task carries its schedule header
  (`maintenance.services.queue`). What a pass emits, the worker signs and writes as
  an `owed` row of the catalog's `rask.events_owed`, which the catalog's relay verifies and publishes (ADR 0230 §9;
  `lakehouse.events.owed_rows`, `maintenance.runtime.collaborators`): maintenance holds no publishing bus user. It takes one task at a time and heartbeats it
  every `maintenance.queue.heartbeatSeconds`, so a killed replica's task goes to another after `ackWaitSeconds`; a replica
  whose heartbeats the bus stops answering ends itself before that ack wait runs out (`Worker._tell`), its telemetry
  flushed only within what the lease leaves (`Worker._end_process`), as does one whose heartbeat ends by an error nothing expected (`Worker._keep_alive`), one whose drain
  ends with a pass still running ends there (`Worker.drain`), each pull has a subscription of its own, and a pass
  holds a claim on its table in the MAINTENANCE_CLAIMS bucket that another pass waits out (`Worker._claim`), so two
  passes of one table never overlap; a claim that finds the bucket gone ends the replica's task loop
  (`TaskQueue.claim`); a replica whose session the bus ends for good (the signing key scoped to its bus user
  withdrawn) ends itself and starts again, asking the bus's signer for a session with its pod's token; a signer that
  refuses or does not answer a connect is logged once and retried, and a session near its end, or one that ran out, is asked for again on the same
  connection (`TaskQueue.connect`); a pass
  past twice `maxPassSeconds` ends its replica, and a task that outlived its worker on all `maxDeliver` deliveries is
  ended unrun on the one more the consumer allows. The worker counts each task retried, delivered past its first delivery
  (`maintenance.tasks.redelivered`, a worker's death included), ended, completed (and its time from claim to ack), each
  task's wait from its queuing to its first delivery (`maintenance.tasks.wait`), each store event by how it settled, and
  each fired schedule the queue refused, and samples every 15 s each stream's depth and oldest message's age and each
  durable's undelivered (`maintenance.queue.waiting`), ack-pending and redelivered counts
  (`maintenance.services.queue_sampler.sample_queue`, `maintenance.queue.*`), which the `maintenance` alert group reads:
  `MaintenanceQueueStalled` pages when tasks wait and no delivery awaits an ack for ten minutes. Each task's run is a consumer span
  (`process maintenance.task.<kind>`, `Worker._traced`) of a trace of its own, linked to the span that queued it, whose
  context rides the message's headers. Measured 2026-11-13, the
  queue costs 3 to 6 ms a task and its rate is the replica count over the pass time (ADR 0198's amendment of that day). With
  store events expected, the hourly audit also reads each governed bucket's event configuration and reports each
  sending no `s3:ObjectCreated:*` event, counting each bucket once per audit on `maintenance.store_event_buckets.checked` by
  outcome (`configured`, `without`, `unknown`; `maintenance.services.bucket_events`, alerts `MaintenanceBucketWithoutStoreEvents`
  and `MaintenanceBucketStoreEventsUnknown`). The write-event lane (`maintenance.arrivalEnabled`): the worker pulls each
  commit's announcement on `lineage.events.v1` from a durable consumer of its own, `maintenance-arrival` on LINEAGE,
  begun at the events published after it (`Worker.run_arrivals`, `maintenance.services.arrival.Arrivals.hold_task`), and
  checks a write's signature before it acts. An announcement (`maintenance.services.arrival.lane_task`) holds one
  follow-up pass `commitPassDelaySeconds` (300) out unless one is held already, so a burst of commits makes one pass; a
  table's drop (`drop_table`) queues its trash task instead. One the worker cannot settle is handed back after a growing
  delay and ended on its `maxDeliver`-th delivery, each outcome counted on `maintenance.arrivals.settled` (`held`,
  `covered`, `ignored`, `refused`, `unreadable`, `retried`, `ended`). A table's pass
  (`maintenance.services.table_pass.run_table_pass`) expires the table and each branch once it has
  `minVersionsToExpire` (20) reclaimable versions, refreshes its due record, reads its committed files (below), and
  schedules its next pass (`next_due`: the earliest a version or a staged manifest comes due, held to the policy's
  cadence, never later than `recheckHours` (24) and never sooner than 60 s; a pass that could not decide, or found the
  table's history fenced or its policy changed while it ran, is tried again after `retrySeconds`). The hourly audit opens no table and queues each table
  and trashed object that holds neither a schedule nor a queued task, which bounds a lost announcement or schedule to one
  firing (`maintenance.services.audit.run_audit`, reading the trash with `trash.every`); one already released gets no
  task, which would end holding nothing. The chart's stream Job reads MAINTENANCE_SCHEDULES back and fails unless it allows
  message schedules, which nats-server older than 2.12 drops without a word. A table's pass also deletes each `_versions/<n>.manifest-<uuid>` a stock writer staged for a version the table already holds, once it is ten minutes old (`expiry.STAGED_MANIFEST_GRACE`): a commit that lost its version leaves one, Lance's listing drops the name so `cleanup_old_versions` never does, and the write tier grants no delete ([[LH-529]]). The same step deletes a detached manifest (`_versions/d<id>.manifest`) once it is an hour old: every catalog commit writes one to judge its version and deletes it, so one still there belongs to a commit that died between the two, and Lance's cleanup keeps it (measured on pylance 13.0.0, [[LH-401]]).
  The pass's pre-vend probe and its next-pass time count what a pass would reclaim with Lance's own `explain_cleanup_old_versions`, under the arguments the pass's `cleanup_old_versions` takes, the time asking with the age a version will then have (`table_pass.versions_due_at`, [[LH-562]]); the catalog's GC preview names the versions by `catalog.core.version_retention`, since Lance's explanation counts them only.
  Compaction, index builds and index optimize are a bring-your-own job's, committed through `version/create` (below);
  `CreateTableIndex` answers 406 naming that path. An erasure's rewrite is a bring-your-own job's too (ADR 0163,
  [[LH-493]], below). The maintain vend tier goes to the maintenance identity only (LH-473, #599).
  `catalog/api/maintenance_mode.py` is read-only maintenance MODE (503 + Retry-After), not this. A table's version
  reclamation has ONE owner, maintenance's expiry (each root's `__manifest` is the catalog's, below): Lance's commit-path auto-cleanup (`lance.auto_cleanup.*`) deletes inside
  whichever writer commits, past a hold and a protected base. No door arms it (the property guard refuses the keys),
  `version/create` refuses a commit that does, every committing catalog door disarms the ref first
  (`core/namespace.disarm_commit_path_cleanup`; the erasure door every ref, so the job's commits are admitted), the
  restore door refuses an armed version, and the
  table's pass has the catalog delete every such key before its refusal gates, as the backstop for a table nobody commits
  on (LH-245): `POST /management/v1/table/{id}/maintenance/disarm`, at `can_maintain` (ADR 0204).
  A table's compaction plan has ONE source too, its maintenance policy: Lance plans from `lance.compaction.*` manifest
  config whenever a plan names no option (`lance_docs/lance/format/table/table_config.md`), so the property guard
  (`core/formats.compaction_config_keys`), `version/create`, the register judge (`table_bases.judge_registered_table`)
  and the restore door (`tables.writes.refuse_a_restore_carrying_refused_config`) refuse every such key ([[LH-538]]).
- **Maintenance sizes by policy, never by a name.** The due list plans a compaction at the #50 policy's
  `target_rows_per_fragment`, else Lance's own sizing. A size guessed from a path or a label would be applied silently
  forever, so nothing derives one.
- The reconciler reports cross-store drift and deletes nothing until its report runs clean. It runs as two tasks of
  its own (`maintenance.services.audit`), each a NATS message schedule the worker asserts at its start and every 15
  minutes, so a purged schedules stream heals: the hourly AUDIT (`maintenance.queue.auditSchedule`, `@hourly`) walks
  no storage, so it opens no table and lists no bucket, and the daily SCAN (`scanSchedule`, `0 30 0 * * *`, a six-field
  cron: nats-server 2.15.2 refuses a five-field one) adds the storage walk (discovery: `unregistered_datasets`,
  `absent_datasets` and the walk's own `incomplete` notes), then the trash purge that report certifies. The purge's gate
  (`purge.report_is_clean`) is the drift report alone (owner, 2026-11-10: "Drift report only"): no gating finding, no
  category unavailable but those that judge only grants (`UNREAD_BY_THE_PURGE`), no source incomplete, and storage walked (the hourly audit's report is refused). What is inside a live table, its unreferenced files, is no part of it:
  it changes nothing about which bytes the purge deletes. The audit also holds an orphan check, a jittered time within
  a day out, for every live table holding neither a check's schedule nor a queued check. Each runs once per firing, on one replica
  whatever the replica count: its schedule fires on a subject of its own, and the queue holds one task per subject. The
  two share one claim (`queue_worker._claim_key`, `reconcile`), since each repairs the estate from a report of its own: they
  never run at once, and the scan fires off the hour so it rarely waits. Maintenance runs no fixed timer; the estate's
  nine are the catalog's (`catalog.services.timer_windows`, `catalog.api.timers`).
- **A record written during a sweep is never treated as missing** (#874): `reconcile.load_sources` reads in the order the
  doors write. The projects and warehouses come first (the warehouses name the roots scanned and judge
  `unreachable_namespaces`), then the manifests, then the grant census and the bucket listing. Then it waits until every
  transaction open on the server when the census was read has ended (`_settled`: its own xid as the horizon, since a
  read-only snapshot's `xmax` does not cover an open transaction holding the newest id), bounded by the catalog's request
  deadline (`MAINTENANCE_CATALOG_REQUEST_DEADLINE_S`, from `catalog.requestDeadlineSeconds`), and only then reads the rows
  the evidence is subtracted from. Past the bound, the row-derived categories are unavailable. `ghost_tables` subtracts from
  every table row's uuid (trashed and mid-create included), as the catalog's revoke judges (`grant_reconcile.row_refusal`);
  `ghost_namespaces` subtracts from every uuid the indexes of the roots read after the census record and from every
  namespace row that keeps its grants (in the trash, or owing a step), the rows read once and then the indexes, a
  candidate list the catalog's door judges again under its claim (`reconcile._read_standing_namespaces`;
  an unreadable root or a namespace carrying no uuid makes it unavailable, which does not gate the purge,
  `purge.UNREAD_BY_THE_PURGE`), and a namespace whose create is still being settled is kept by the catalog, which reads its filing;
  `unreferenced_projects` counts only projects standing both before the census and after, and `unlinked_objects` only the
  tables and namespaces that stood under one name on both sides of it with no step owed after it. A bucket younger than the
  deadline and claimed by no row is left to the next sweep as an `incomplete` note, since a warehouse create provisions
  its bucket before its row's transaction begins. Every warehouse create is a request to that door, the rask operator's
  included, so a row commits within the deadline or not at all.
- **OpenFGA rejects a bare-type Read.** `read_tuples(obj="project:")` with no user is HTTP 400
  (*"the object id and user cannot be empty"*), and the wrapper reports it as
  `ServiceUnavailableError` — so it presents as a permanent outage on a healthy server. To enumerate
  by type, read the WHOLE store unfiltered and bucket client-side; governance tuples are
  admin-frequency, and a real estate fits in one page. Measured live 2026-08-04, after four detectors
  shipped green against a double that accepted the filter.

## Gotchas

- **An `Idempotency-Key` converges a resent write; it is optional on every keyed door, and which doors are keyed is
  one rule** (the module docstring of `catalog.api.idempotency`, XC-219): every door whose write a blind retry would
  apply AGAIN. That is a table's create, declare, drop, undrop, rename, deregister, register and restore, the four row
  writes (insert, merge_insert, update, delete), a namespace's create, drop and undrop, and a project's and a warehouse's
  delete. No other door takes one: its blind retry is refused (a column's add, alter or drop, a tag's or a branch's
  create or delete, `version/create`) or sets the same state again (a metadata update, a project's or a warehouse's
  create). A key is one request of one operation on one object (the door, for an insert its mode, for a row write its
  ref, and the object's canonical id, plus the SHA-256 `request_digest` of the body bytes as received, every query
  parameter as sent and the `x-rask-*` run headers), answered with its first response when the same request is resent;
  the key sent with a different request (other bytes, even the same rows encoded differently, or other parameters), or
  on another door or object, is refused 400 (code 13). A claim given back after a refusal is taken by the corrected
  request under its own digest. A door that declares no body (a table's drop and undrop, a namespace's undrop, a
  project's or a warehouse's delete) reads none, and its digest is of its parameters. The digest is taken in
  `KeyedDoor.begin`, after the door's authorization, off the event loop, without copying the body.
  The declare door remembers its answer without the credential it vended: a replay's caller asks DescribeTable for one.
  A key is a row of the catalog's database (`rask.idempotency_keys`, `catalog.services.idempotency_records`): a claim is
  one transaction that inserts the row or locks and judges it. An attempt holds the key for a lease on the database's
  clock (`LEASE`, 60 s) its request renews every 20 s; a fault (a 5xx or any other exception) ends the lease at once
  (`mark_lost`) and a refusal gives the key back (`release`), except a takeover refused as of unknown outcome
  (`Converge.outcome_unknown`) and a key whose row records a planned commit (`release` checks `planned_versions`):
  their lease ends, so the next resend is judged the same. A claim whose lease ended unanswered is taken over, and the
  claim says so (`TakenOver`): a row write run again would apply twice, so the four row writes stamp the key and their
  answer on the commit (`rask.idempotency_key`, by the caller's scope, and `rask.idempotency_answer`, the response's
  fields besides the version; neither may ride a stock commit), and land as exactly the version each attempt records
  before it commits (`idempotency_records.plan`, through `commit_stamped(fence=KeyFence)`), which reads the committed
  versions any attempt under the key planned before each plan and raises `CommittedUnderKey` for the one carrying the
  key; the door answers from
  it without announcing again ([[LH-577]], `endpoints.data._keyed_commit`). Each records its answer right after its
  commit, before the lineage emit, so a failure after the commit is answered on resend rather than run again. The
  catalog's timer `catalog-idempotency-expiry` deletes the rows past their lifetime (`catalog.api.idempotency.LIFETIME`,
  a day), never one an attempt holds.
  Every other keyed door claims through `KeyedDoor.begin(target=, takeover=, captured=)`, the key bound to the route
  that matched (`door_endpoint`), and `takeover` is required (`Takeover`): JUDGED (a judge, `Announcer.landed`: answered
  from what the lost attempt recorded with `Converge.intend` before it changed anything, run when its evidence is not
  there or nothing was intended; the recoverable drop, whose row carries the id the drop minted (`drop_id`,
  `TrashRecord.drop`), evidence `TrashedUnder`, which its announcements are filed under too: its mark is its commit, so
  `Announcer.landed` reads it landed if and only if the row is marked by that id, with no read of the store; the trash
  release refuses while a filing on the object stands, so no purge ends a row before its drop is told; a table's create
  (not Overwrite), declare, register, undrop, rename and deregister and a namespace's create and undrop are judged too, a
  create on the uuid it minted before it wrote and passes to `creation.create_table`, landed once the name resolves,
  written, to it) or `"unknown"` (refused 409 code 14, the claim kept: restore, an undrop still owed, which the catalog may
  take back, a create with mode=Overwrite, a namespace's drop, a project's and a warehouse's delete). A second run is refused as unknown too when the
  name now names another object than the claim captured, and a judge whose read fails (a store or database that does not answer) is. A drop, a deregister and a rename keep on
  their claim the object their name resolved to (`Captured`); a resend whose name holds nothing is asked the same rung
  on that object by the router (`decisions.require_rung` → `idempotency.captured_object`), and anything else (no key,
  no record, another caller, door, name or request) meets the refusal any missing name gets. A deregister, and a destroying drop
  that left nothing for the purge, revoke the grants, so their resend is refused as a missing name is; a destroying drop whose bytes wait
  for the purge keeps them until its release, and its resend is answered its first response.

- **`update_table_schema_metadata` MERGES — the spec text ("Replace schema metadata") is wrong about
  every backend.** Probed against a real `dir` backend: posting `{owner}` over `{owner, tier}` leaves
  `tier` standing. So omitting a key cannot remove it, and the spec's request model types `metadata` as
  a strict `{str: str}` that cannot carry a null — which left table properties with no delete at all,
  and `str(None)` writing the literal string `"None"` onto the table. Since #78 a `null` value DELETES
  the key: no-null bodies stay on the native spec op, a body with any null routes to
  `tables.schema.update_schema_metadata` (pylance's `update_schema_metadata`, the same dialect
  `update_field_metadata` already speaks). **Never `replace=True`** — the map a caller holds came from
  `tables.schema.user_schema_metadata`, which excludes `lineage.*` and `rask.*`, so a replace silently destroys the #21
  self-describing coordinates. **Those two namespaces are the platform's** ([[LH-208]],
  `catalog/core/provenance_guard.py`): a set or a null of any `lineage.*` / `rask.*` key is refused 400 at
  this door before the route split, in a create payload's schema metadata, in create `properties` and in an
  `insert?mode=overwrite` payload (whose body then carries the table's own schema and field metadata) and a
  `create?mode=Overwrite` over an existing table, which must keep each provenance column and key field at
  its type and is written with the table's own fields and reserved metadata
  (`provenance_guard.keep_provenance`, [[LH-242]]: the Overwrite is a new version of the same table, its
  grants and history intact, recorded as `overwrite_table` with lifecycle state `OVERWRITE` and announced on no
  control action, since no table came into being, committed by `commit_stamped` and refused 409 code 14 when the
  table's schema changed since the request read it; `insert?mode=overwrite` keeps the schema and so stays at the writer
  rung, ADR 0099, [[LH-415]]); the
  platform writes them with pylance directly, and a client creating from an upstream's schema strips its
  schema metadata first. `description` is the one user-facing reserved key (the
  console renders it under the table name); everything else in that map is opaque user data.
- **`drop_columns` / `alter_columns` refuse to drop, rename or re-type the table's key** ([[LH-208]]): every field carrying
  `lance-schema:unenforced-primary-key` plus its ancestors, by metadata, in any table. Measured on pylance
  12.0.0, Lance itself accepts all of those (a re-type strips the key); it refuses only `nullable=True` on
  the key (mapped to 400 in `lance_refusals.column_op`) and changes to the key's field metadata.
- **`register` judges what it attaches: the location's spelling, its overlaps, reader flag 256 and the
  bases the dataset declares** ([[LH-279]], `catalog/services/table_bases.py`). The `dir` backend
  registers a location without opening it (measured on pylance 12.0.0: a mixed table, an absent location
  and a nested path are all accepted) and keeps no location exclusive. BEFORE anything is attached,
  `require_registrable_location` refuses an absolute location; one whose spelling is not the place the
  store opens, by the base judge's own rule (`base_refs.names_a_location`, each segment percent-decoded
  once: one that decodes to empty, `.` or `..`, holds a control character or a `?`, or gains a `/` or `\`
  from the decode — pylance drops the tab from `x/.\t./<victim>` and opens the victim, and the store keeps a
  `?` under a re-encoded name, [[LH-435]]; every judge asks the same rule, [[LH-510]]); a segment holding IAM
  policy syntax once decoded (`vending.IAM_POLICY_SYNTAX`: `*` and `?`, which IAM reads as wildcards, and `${`, a
  policy variable, in every policy a credential for the table is scoped by, [[LH-437]], [[LH-526]]); a segment
  beginning with `_` once decoded; one equal to or containing the control root; and one overlapping a configured
  base ([[LH-204]]).
  Any other `%` is a name: `describe_table` answers a registered location's non-ASCII characters percent-encoded
  (`räksmörgås` -> `r%C3%A4ksm%C3%B6rg%C3%A5s`), so a rule refusing every `%` would strand those tables. A first segment
  spelled as a uuid is refused: the catalog lays out the tables it makes there ([[LH-520]]).
  A location too long for the policy of a write credential, the longest of a whole table's, is refused too, judged by
  building that policy (`CredentialVendor.policy_characters`, from `table_bases.judge_before_registering`).
  AFTER the register, its row already holding the location, `judge_registered_table` opens the dataset at
  the location the backend RESOLVED: another registered table overlapping it, flag 256 (mixed data file
  versions, sticky; the message names the recreate remedy) or a declared base nothing sanctions is a 400
  `InvalidInput`; any other feature flag pylance cannot open or maintenance refuses
  (`features.describe_gc_unsupported_flags`, inline deletions among them) is a 406 (code 0); an open the store did not
  answer is a 503 and a dataset that is there and does not open a 500 (code 18,
  `lakehouse.problems.outage.store_refusal`); each deregisters what the call attached. An absent location
  still registers.
  Never gate this on `unsupported_features()`: a table created with one external blob prefix in `initial_bases` sets flag 16 and would be
  refused. The catalog's own re-registers (table and namespace undrop) log `restored_mixed_file_versions`
  instead of refusing, so a governed table is never stranded in the trash. A re-register that lands on
  the 409 path writes no tuple ([[LH-586]]); it converges the table's base record (rows of the catalog's database, `rask.base_records` and its
  `rask.base_entries`, keyed by the location's decoded path so a deregister keeps it for the bytes; a claim's create, add or
  re-pin is one transaction, and a failed write releases exactly what its claim changed, `lakehouse.records.base_registry`), never for a flag-256 dataset or one
  declaring a base nothing sanctions, and a refusal
  whose detach fails is a 503 `PartiallyAppliedError` naming `attached: true`. A registration at a location a table's
  row holds, whatever step that row owes, answers the occupied-location 400 code 13, before any clone-ending check. Only
  `main` is judged. Pinned by `services/catalog/tests/test_a_register_refuses_a_table_that_mixes_file_versions.py`
  (flag 256) and `tests/integration/test_a_planted_base_is_refused_and_freezes_nothing.py` (spelling,
  overlaps and bases).
- **An external blob base is per table, on request, and never vended** ([[LH-209]]). A create registers
  one only when the request names it in the door's `external_blob_base` query parameter (never a
  schema or property key, which LH-208 refuses), inside a `LANCE_EXTERNAL_BLOB_BASES` entry approved for the table's
  warehouse and outside every governed root and bucket (the catalog and control roots, reserved and warehouse-claimed
  buckets: `table_bases.requested_external_blob_base`); a plain create registers none, so Lance refuses its
  `Blob.from_uri` rows. **Each approved base names its warehouses, and nothing admits a free pointer** ([[LH-410]]):
  `LANCE_EXTERNAL_BLOB_BASES` is a JSON object, base URI to warehouse ids (chart `vending.externalBlobBases`, a map
  whose schema refuses an entry naming none), so a source approved for one tenant is not one another tenant's creator
  registers a base over; the blob door reads a pointer with the
  catalog's own identity and network position. `version/create` accepts a kind-3 descriptor only through a base the table's RECORD holds
  as `external_blob`, never one merely configured or in the manifest. A vend drops every pointer base
  (recorded `external_blob`) from the grant and still vends direct; external bytes
  are served by the blob door. The doors that read or vend judge a base by the table's record alone
  (`BaseJudge.from_settings`): an approved entry admits a base only where a door records it, the create naming it or
  the register door, which asks the entries approved for the table's warehouse and no governed storage
  (`BaseJudge.judge`, `GovernedStorage`). A base planted inside an approved entry past every door is therefore
  sanctioned by nothing and refuses the table (409 code 19); maintenance keeps configuration's standing
  for protection. A pipeline deriving a table from one names its upstream's base as
  `external_blob_base` on the create. The vendor's allowlist is
  `LANCE_MULTIBASE_DATA_BASES` alone. Pinned by
  `tests/integration/test_an_external_blob_base_is_authorized_per_table.py` and the planted-base case of
  `test_a_forged_fragment_is_refused_and_the_table_is_unchanged.py`.
- **A vend's tier is one FGA rung's allow-list over the Lance layout** ([[LH-202]], [[LH-229]],
  `vending.build_session_policy`). Every tier lists and gets `<prefix>/*`. `write` (`can_write_data`) is a
  managed-versioning writer (ADR 0157): put on what a commit needs under the ref it writes
  (`lakehouse.lancekit.table_layout.WRITER_PUT_GLOBS`: `data/`, `_transactions/`, `_deletions/`, `_indices/` and a
  staged `_versions/<n>.manifest-<uuid>`) and an explicit Deny on every final manifest under it at any depth
  (`*.manifest`); nothing under `_refs/`, no version hint, no delete. The table's own write credential also puts
  under `tree/*` ([[LH-490]], ADR 0164): a stock client opens a branch with the table's `DescribeTable` and stages
  the branch's commits with it, and `can_write_data` writes every branch. Measured on MinIO
  `RELEASE.2025-04-22T22-12-26Z`, that grant leaves a write credential fitting a table prefix of 89 characters at a
  63-character bucket, inside a 2,048-byte session policy; RustFS enforces the same 2,048-byte limit, counted after it
  re-serialises the policy, and its boundary is unmeasured (measured 2026-10-18; `rask-rustfs` §2). The catalog sends the policy as compact JSON and refuses one past 2,048 characters before any exchange, 500 code 18 titled `SessionPolicyTooLongError` with its length and the limit as extension members; with `vending.encryption` naming an SSE-KMS key (its key ARN, refused at boot otherwise) every tier's session may `kms:Decrypt` with that key, and write, maintain and probe also `kms:GenerateDataKey`, only through S3 (`kms:ViaService`). The warehouse create door's probe then writes and reads back an object encrypted with it (`encrypted_write`), so a store whose role holds no grant on the key is refused 400 code 13 ([[LH-262]]). The
  Deny is load-bearing, measured on MinIO (LH-469, #594) and enforced by RustFS's Deny-first evaluation (R3): the
  staged Allow also matches
  `<n>.manifest-<uuid>.manifest`, which pylance reads as a final manifest, and `tree/*` reaches every branch's
  `_versions/`. The catalog finalizes what the writer staged (`version/create`, below). `maintain` (`can_vend_maintain`) gets and deletes on the whole prefix for
  cleanup and puts nothing of the table (ADR 0204, [[LH-575]]: maintenance's commits are the catalog's, at its maintainer
  doors), with an explicit Deny of delete on `<prefix>/_refs/*` (`lakehouse.lancekit.table_layout.REFS_GLOB`), plus, on
  the control root nothing, and get/delete on the table's own data directories, those of its declared bases its base record holds as
  `data` entries (`vending.VendableBases`, [[LH-286]]); every other base is read-only at every tier. The warehouse scope
  probe signs with `probe` (`vending.SessionTier`): get, put and delete in its probe prefix, which no door vends, since a
  door's `tier` query takes only `vending.Tier`. The management vend door checks the one rung its
  tier names, never either. A put over an existing key is the residue no session policy can refuse, so it is DETECTED
  ([[LH-419]], ADR 0184): every catalog commit records each file it adds under the table's root (data files, blob sidecars,
  deletion files, index files and its transaction file), with the ETag and size the store answers, before its version is
  announced (rows of `rask.committed_files`, `lakehouse.records.committed_files`, one a file, written by `version/create` before it judges a stock commit's files, by
  `commit_stamped` before its finalize, and by the create door's write of a new table and an unkeyed append, which Lance commits itself,
  just after it lands, logging `committed_files_unrecorded` at ERROR and counting `catalog.committed_files.unrecorded`,
  which warns, when that write fails or a create's outcome stays unknown), and each pass of the table reads every recorded file again against one listing
  of the table's root (`maintenance.services.committed_files`, `lakehouse.storage.stored_objects.listed_identities`: a request per
  thousand objects rather than a HEAD per file), the table's rows read in one query (`committed_files.of_table`), and a
  reclaimed commit's rows forgotten on maintenance's own role. The store's event of a write
  under the table (on `store.events`, which the store's operator configures per bucket, `objectStore.events`) holds
  that pass `commitPassDelaySeconds` out (`maintenance.services.store_events`, ADR 0198 decision 3); a delete is not
  acted on, and the table's daily recheck backs up an event that never arrives. A recorded file
  held with another ETag or size, or gone while a retained version names it, is named in `overwritten_files`, logged
  `committed_file_overwritten` and counted `maintenance.files.overwritten`, which pages (`CommittedFileOverwritten`). A
  record is forgotten only once no retained version names its files and the store holds none of them. The platform store keeps object versions to restore it (`rask-rustfs` § 8). Prevention
  waits on upstream: stock pylance sends `If-None-Match` only on manifests, and object_store has no conditional
  multipart. A file named through a base is not recorded, since no vend puts there, and a registered table's files are
  recorded only from its first commit through the catalog. The table size door (`GET /management/v1/table/{id}/size`,
  `catalog.services.tables.sizes`) sums the same rows for the files main's latest version names, and answers `complete: false`
  where one of them has none and the version has a blob column or its manifest gives no size for the file.
  **Each vend is a session of its own** ([[XC-083]], ADR 0170): the catalog exchanges its OWN projected ServiceAccount
  token through STS `AssumeRoleWithWebIdentity` with that session policy, named for the verified caller
  (`vending.role_session_name`: the subject made readable, ending with a digest of it, so two callers never share a name), and a refused or unanswered exchange answers 503 code 17 (`vending.vend_or_refuse`).
  The catalog holds no store key: its own IO signs with an hour's session of the same token, renewed at half life
  (`lakehouse.storage.store_session`), so a running catalog never needs a restart for its credential.
  **The spec doors vend the highest tier FGA grants the caller** (ADR 0156 C3, `write_doors.spec_vend_tier`):
  `DescribeTable` and `DeclareTable` vend unless the request sets `vend_credentials` false (unset, the spec lets the
  server decide), write on `can_write_data` (judged by the write judge) or on `can_read_data` with `can_maintain` (a
  compaction job's rungs, whose commits `version/create` admits for a compaction alone, ADR 0162, and whose puts can
  overwrite a committed data file as a writer's can), read on `can_read_data`, otherwise none.
  Every mint, at all three doors, writes the `vend_credentials` audit record with its `tier` and `door`. A stock
  client opening through the namespace therefore signs with the vended credential, not its own
  (`services/catalog/tests/test_a_stock_client_opens_on_the_vended_credential.py`). The endpoint a vend names
  is `LANCE_S3_VENDED_ENDPOINT` (chart `vending.endpoint`), else the catalog's own `LANCE_S3_ENDPOINT` ([[LH-489]]):
  pylance applies vended options over the client's own, so an off-cluster writer reaches only what is vended. The
  dev estate vends the RustFS fixture's node port (`DEV_VENDED_ENDPOINT`); the warehouse scope probe keeps the
  catalog's own address. Under `web_identity` both spec doors name the store in an answer that holds no key too
  (`CredentialVendor.store_options`), since a stock client that is not told it asks AWS for the bucket. The maintain tier opens to
  `can_vend_maintain` alone ([[LH-473]], ADR 0156 C4): the model's `maintenance` relation, which the catalog writes
  for `LANCE_FGA_MAINTAINERS` on every warehouse (`cascade_tuples`, backfilled at startup; on the estate's own
  warehouse, which has no record, the declaration converge) and no grant door hands out. The list holds principals, maintenance's service-account principal
  (`kubernetes~system:serviceaccount:<ns>:<release>-sa-maintenance`, `lance.saSubject`), each written as the user it is
  (`fga_ids.user_object`); a bare name in it is refused when the catalog's settings are read ([[LH-063]]). An owner is a
  maintainer and keeps the maintainer doors, and is
  not vended the tier. The tier gets and deletes on the table's prefix but `_refs/` and puts nothing at all
  (its hold of the table's history is a row of the catalog's database): maintenance's one commit is the catalog's, at the maintainer door
  `maintenance/disarm` (ADR 0204, [[LH-575]]), and the warehouse scope probe signs with a `probe`
  tier of its own, which no door vends. The management door refuses the tier 409 code 19 for a table whose maintenance policy keeps its
  whole history (`cleanup_enabled` false, `lakehouse.records.maintenance_policies.PolicyRecord.keeps_whole_history`, gate
  `require_reclaimable_history` in `api/v1/endpoints/credentials.py`) or is there and cannot be read as a policy (it may
  be the hold, and no retry reads it otherwise), and 503 code 17 when the store did not answer the policy read; and
  maintenance's probe asks no vend for such a table.
  **The trash is the catalog's to end, and maintenance deletes only a due record's bytes** ([[XC-084]], ADR 0197).
  Maintenance's own canned policy writes nothing (`lance.objectStorePolicy.maintenance`, `chart/templates/_helpers.tpl`):
  its due list, cadence stamps and committed-file rows are the catalog's database's, so it asks four doors
  under `/management/v1/trash/{kind}/{uuid}` (`api/v1/endpoints/trash_reclaim.py`, judgement
  `services/trash_reclaim.py`, client `maintenance.services.credentials`), each asking `can_reclaim_trash` on the
  estate root, which only the `reclaimer` estate role opens (granted to maintenance's ServiceAccount by the catalog's
  declaration, `lance.fgaEstateRoles`): `POST .../release` revokes the object's grants once the record is past
  its deadline on the database's clock, claiming the row for the release in one statement (`trashing.claim_release`),
  announces a catalog-signed `grant_revoked` per person and stamps the row (`trashing.confirm_release`);
  `POST .../credentials` vends a released table record's bytes session (`vending.ReclaimScope`: list and delete over its
  location in both spellings and its data directories, nothing on the control root, a whole-bucket place refused, and
  none while a registered clone's tag stands on the table, `trash_reclaim.clone_refusal`, ADR 0198 §1);
  `DELETE ...` ends a released object once its place holds nothing (`catalog.services.object_endings.end_trashed`:
  its policy and contract, the records it holds under its uuid, its base record and with it a clone's tags, then its
  row, which holds its location and data directories, and with it a table's history holds), and owes the bus the purge's
  event in that transaction: maintenance's purge or its tombstone sweep signs it and sends it in the request's body, which is refused 400 without one; `POST .../refusals` counts maintenance's own refusals on the row. A door refuses while another request's
  step on the object is owed. The release comes first, so the telling of each person who loses access precedes any
  delete; maintenance's purge selects released rows only (`trash.due_for_purge`, least refused first, as the database
  orders them), and the daily scan releases
  before it purges (`audit.run_scan`), so a record the scan releases is purged and ended in the same run (measured on
  helm rev 25: without the order the purge deleted a drop's bytes and revoked its
  grants unannounced three minutes after its deadline). The catalog judges on reads no session writes: the path's kind
  and uuid, the row it marked, and the row holding the record's location, which must be that uuid's
  (`trash_reclaim.place_holder`); a refusal is 409 code 19 and
  counted on the row (`trashing.note_refusal`: `refusals`, `refused_at`, `refusal`).
  **Maintenance holds no OpenFGA credential** (ADR 0197): its drift reconciler reads the grant census and asks for its
  repairs at `/management/v1/grants` (`GET /census`, `POST /ghosts/revoke`, `POST /tenancy/rebuild`, `POST /links/rebuild`;
  `api/v1/endpoints/grant_reconcile.py`, judgement `services/grant_reconcile.py` and, for a lost link,
  `api/authz/link_repair.py`; `docs/OPERATORS.md`, "Why a link repair cannot race another request", argues each request
  that could, so change it with their write order), each asking `can_reconcile_grants`,
  which only the `reconciler` estate role opens. The census leaves out the deployment's own objects, and the catalog
  judges each candidate again on its own reads. A lost link is asked for from `unlinked_objects` and from
  `ungoverned_tables` (a table with no tuple at all; its own grants stay lost), and an object linked to another container
  never is (`repair.plan_links`). The census reads the whole store page by page, keeping one count per object (a project's `child` tuples left out, or one that lost its admin would count as
  held) and the link tuples of each warehouse, table and namespace, bounded by time, not pages: the catalog's request deadline (300 s; 5.5 ms a page of
  100 tuples on the dev store, measured 2026-12-11, so about 54,000 pages). It ends as a 503 (code 17) on a page OpenFGA
  does not answer, on a continuation token it hands out twice, or when that deadline passes before the last page
  (`fga_reads.census`, log `openfga_census_deadline_passed`, [[LH-635]]); maintenance then logs
  `reconcile_source_unavailable` (source `fga:tuples`), its `reconcile_report` lists the eight categories built on the
  census as unavailable (`ghost_projects`, `ghost_warehouses`, `unreferenced_projects`, `untenanted_warehouses`,
  `ghost_tables`, `ghost_namespaces`, `ungoverned_tables`, `unlinked_objects`; their `maintenance_drift_items` series
  keep their last count, `rask.drift_counts`), and the expired-trash purge waits, since five of the eight are not in `purge.UNREAD_BY_THE_PURGE`
  (`ghost_namespaces`, `unlinked_objects`, `untenanted_warehouses`, which judge only grants). No alert
  names it. `READ_MAX_PAGES` bounds one object's or one subject's read alone. Maintenance waits for the census and for a
  ghost's revoke up to the same deadline (`catalog_request_deadline_s`) and a small margin past it
  (`_PAST_THE_CATALOGS_DEADLINE_S`), so the catalog's own deadline answer arrives first; every other door ten seconds.
  **The catalog is the one creator of the authorization store**, and every replica boots as it: the listing of the
  stores named `lance-catalog` and the create run under the advisory lock of that name on the catalog's database
  (`row_locks.store_work`, carried by `auth_lifespan.Publisher`, which cannot be built without an order), since
  OpenFGA keeps no store name unique. The create is sent once, on a client that retries nothing, and a create that fails
  is followed by one more listing, so a create OpenFGA committed whose answer a gateway lost is found, not repeated. A
  replica that waits out the lock ends its boot with `StoreWorkWaitedOutError`, and its restart finds the store.
  The same order, keyed by the store's id, holds the store's **tuple migrations** to one replica at a time
  (`lakehouse.governed.auth.tuple_migrations`, [[LH-635]]): after the model is published and before the pod serves, the
  boot runs each migration the store does not record and records each that ran to its end as
  `tuple_migration:<id>#tuple_migration` on the estate root, so a restored or replaced store is judged by its own record.
  A migration that fails records nothing and ends the boot; one that skips a step for an input the publisher lacks (the
  former lineage account, named from `<release>-sa-catalog` in `LANCE_OWN_ACCOUNTS`) records nothing, logs
  `openfga_tuple_migration_step_skipped`, runs no later migration (they wait, named in its `waiting`), and the boot
  goes on.
- **A classified column is never vended raw** ([[LH-058]], [[LH-207]]). A label is field metadata `rask.classification`,
  set and cleared only through `update_field_metadata` under `can_classify` (plus `can_apply` on each value). Classifying
  is not writing (ADR 0225): a body that changes `rask.*` keys and nothing else asks `can_classify` in `can_write_data`'s
  place (the router's `write_doors._classifies_only`), so a classifier holds no writer rung; any ordinary key or a `replace`
  asks `can_write_data` too. Both vend
  doors (`/management/v1/table/{id}/credentials`, `DescribeTable(vend_credentials=true)`) answer server-mediated when
  `vending.classified_in_any_ref` finds a label on any field, nested ones included, on main or on any branch: a
  credential for any ref reads every ref's files (a stock client opens a branch with the table's credential; a branch
  reads its parent's fragments through a base, `lance_docs/lance/format/table/layout.md` § Shallow Clone). A label never leaves a
  field another way: `alter_columns` and `drop_columns` commit with `keeps_labels` (`tables.commits.commit_stamped`), which
  refuses 400 a commit losing or changing a field's `rask.*` keys by Lance field id (a same-type re-type re-mints the id
  with no metadata, measured on pylance 13.0.0), as `version/create` already refuses for a stock commit; an
  `add_columns` or `update` expression asks `can_classify` unless Lance plans it on an empty table without the labelled
  columns and every column whose name differs from one only in case, since Lance falls back on such a name
  (`tables.commits.expressions_that_may_read_a_label`), so a mistyped one on a labelled table asks it too, and so does
  one that is exactly a labelled column's name, which Lance reads as that column whatever it means in SQL; judged
  on each version the write plans on, before it reads that version (`door_gates.label_copy_judge`); and a
  create, through the door (on the parent namespace's `can_classify`) or a first `version/create` (on the table's),
  that carries a label asks what labelling asks. A vend whose table cannot be opened is refused, never read as
  unlabelled (`vending._open_vended_main`, [[LH-572]]): an outage answers 503 (code 17) and a committed version that
  does not open 500 (code 18); only a table holding no committed version (`table_objects.holds_a_version`) has no labels.
  Pinned by `services/catalog/tests/test_a_classified_column_is_never_vended_raw.py`. A copy made outside the catalog by
  a writer who reads the column is LH-288's.
- **Stock clients commit through `version/create`** ([[LH-471]], ADR 0157). `DescribeTable` and `DeclareTable`
  answer `managed_versioning=true`, so pylance stages `_versions/<n>.manifest-<uuid>` (its `manifest_path` is the
  object-store path: the key, no scheme, no bucket) and asks `POST /v1/table/{id}/version/create`.
  `catalog.services.managed_versions` copies the staged bytes to a DETACHED slot `_versions/d<id>.manifest` with the
  manifest's own `version` field set to `id` (Lance refuses a manifest whose version is not the one asked for, and a
  create has no committed version to `checkout_version` from; the copy is a one-field wire edit of `Manifest.version =
  3`), opens it with pylance, judges it against the version it follows, deletes the copy, and finalizes through the
  `dir` backend's put-if-not-exists. The catalog's own create makes version 1 through the same put
  (`tables.creation._FirstVersionNamespace`), so of two writers of a table that is only declared, creates or stock
  clients, one lands and the other answers 409. The backend finds the table by name, so the create first asks the row
  whether the table it was given still has that name (`table_claims.require_still_named`, 409 code 14). A refusal leaves the table at its version; pylance reports it as an unknown
  outcome and keeps its staged manifest. A version another writer took since the writer staged it answers 409 code 14
  before it is judged (`managed_versions.VersionTakenError`, the spec's 409 for a version that exists) and hands the
  writer the ref's next turn ([[LH-259]]); a version beyond the next answers 400. A read the judgment needs that the store
  cannot serve answers 503 code 17, in Lance's dialect and pyarrow's alike (`lakehouse.storage.outage`), never the 400
  code 13 a stock client drops as its own malformed commit, and an outage once the version may have been written answers 500
  (`CommitOutcomeUnknownError`, `table_claims._written_final`), since a 503 says nothing was applied; only a ref `table_objects.holds_a_version` finds holding no
  committed version follows version 0, and one whose latest committed version does not open answers 500 code 18
  ([[LH-545]], `lance_docs/ns_catalog/namespace/operations/errors.md`). The door admits a writer or a maintainer (`can_create_version`), and the judge
  asks the operation's own rung (`door_gates.require_staged_operation`: the writer operations and a table's first version `can_write_data`, restore
  `can_restore`, rewrite `can_maintain`, an Overwrite after the first version `can_drop` (protection guards a drop, not a write: ADR 0221),
  `Clone` and unknown operations refused); a create at 2.2 with stable row ids and no later change to either;
  reserved schema metadata, the provenance and key columns (the key read by Lance's own parser) and field-level
  `rask.*` metadata unchanged, judged by Lance field id so a rename keeps a label (by path for an Overwrite, whose
  ids Lance mints by position); no
  `lance.auto_cleanup.*` and no change to `rask.*` config; feature flags the commit adds; the base list unchanged and
  sanctioned, and no added file through a base; a new fragment naming a held file, no file, or (on an Append) an
  overlay, a deletion file or row ids below the table's `next_row_id`; each added file well formed, present at its
  declared size and agreeing with its footer, at the table's file version ([[LH-211]], `client_fragments`; a struct may be
  held in part, and a JSON column is stored as `large_binary` marked `lance.json`); each held file as the followed version
  describes it, a field id at most replaced by `-2` (`managed_versions._refuse_changed_held_files`, never by its footer,
  which keeps the columns it was written under), with its stable row ids and every column its files held; the versions
  each row says it was created and last updated at (`row_versions`); the id counters, which rise by no more than the
  commit adds (`managed_versions._refuse_false_counters`); an added file's columns under the names of the version its
  writer opened, at most 100 back (`_versions_a_late_writer_opened`); a field id the commit brings in that a held
  file still carries (a dropped column's), and a field turned not nullable over a null; another deletion file than the
  fragment had, by the rows it deletes and the number the fragment states; a `Restore` with the fragments, schema and
  index section of the version it names; a
  `DataReplacement` with `data_change=False` with the values it replaces, row by row; an index over fragments of the
  version it was built on or of its own earlier segments, and a held segment as it was described, whose bitmap gains only
  a new fragment of rows it covered and keeps none where the commit writes the indexed column anew (`held_indices`), and a new
  index with its files, except a vector index covering no fragment, which Lance writes until there is enough to train on; what a new index's files hold is not judged, so whoever may commit
  an index can hide rows from the queries that use it; blob
  sidecars against the table's recorded external bases, every descriptor wherever its blob field lies beneath a Struct, List or LargeList ([[LH-539]]); the primary key across new rows and carried rows (`primary_keys.refuse_repeats_in_version`, across every row when the commit names another key, over at most `MOST_ROWS_A_KEY_IS_NAMED_OVER` rows; every catalog door's commit meets it too, in `tables.commits.commit_stamped`, [[LH-540]]); a
  rewrite's `require_compactable`. The finalize is announced with `emit_committed_write`. A lost answer is Lance's own
  to recover ([[LH-491]], `verify_commit_outcome` in Lance's `rust/lance/src/io/commit.rs` at v13.0.0): it reads the
  version back and keeps the commit only when the inline transaction there is the one it staged, so the finalize must
  land the writer's transaction byte for byte
  (`test_a_commit_whose_answer_is_lost_lands_once_and_the_client_gets_its_version_back`). **A branch commit is served
  the same way** ([[LH-490]], ADR 0164): pylance stages it under `tree/<branch>/` and names `branch`; the judge opens
  it at the branch's own location (`managed_versions.CommitRef`) against the branch version it follows, judges its
  bases against the table's root, and finalizes with `branch`. A branch is created through `CreateTableBranch`
  (`branches/create`), which writes its ref: Lance's own `create_branch` commits a `Clone` and then writes
  `_refs/branches/<name>.json` itself, which no writer is vended, so `version/create` answers it 404 (code 22) naming
  the door. The compaction gate (`lakehouse.compaction_gate`, shared with maintenance's due list) weighs
  only bases outside the table, because a branch reads its parent through a dataset-root base on the table's own
  root. Pinned by
  `services/catalog/tests/test_a_stock_client_commits_every_operation_through_version_create.py` and
  `tests/integration/test_a_forged_fragment_is_refused_and_the_table_is_unchanged.py`. `register` still judges file
  versions on its own door.
  **A compaction or an index commits here too** (ADR 0162). Lance's compaction protocol makes two commits,
  `ReserveFragments` (which may only advance `max_fragment_id`) then `Rewrite` (every row kept, by stable row id or
  by count; `require_compactable`), and both need `can_maintain` and no writer rung: the `maintainer` rung,
  which an owner holds and the grant doors hand a job's own identity (`manage_grants`, or a maintainer holding
  `pass_grants`), with `reader` to read what it rewrites; a service account is never an owner (LH-433). The
  bring-your-own compaction job compacts each table the due list names it this way. A `CreateIndex` changes no data
  and needs the writer rung, except an UPDATE of indices the table already has, which a maintainer may stage too
  (`INDEX_UPDATE_RELATION`, `can_create_version`, [[LH-632]]): every index it adds keeps the name, fields and type url
  of an index the version it follows has, and every segment it removes is theirs
  (`managed_versions.updates_existing_indices`, what every `optimize_indices` commits, measured on pylance 15.0.0); a
  new index, a retyped one and a drop stay the writer's. Each new segment lives under the table's own
  `_indices/<uuid>/` with its declared files present and the index opening. A compaction of a table a registered clone
  reads is judged as any other: the clone's tag keeps the version it reads, whatever the compaction and the cleanup
  after it remove (ADR 0198 §1, `lakehouse.records.clone_sources`). The register door takes that tag,
  `rask.clone.<sha256 of the clone's location>`, on the source version the clone's first transaction (a shallow
  `Clone`) names, under the source's history fence (`table_bases.admit_clone`, `clone_sources.take`). It takes one on EVERY table the clone reads through: a clone of a clone reads the first source's files where they are (measured on pylance 13.0.0), so it tags that source too, at the version its own source's record pins, and the end of the clone between them releases only that clone's tag. A clone of a source branch names `<source>/tree/<branch>` and `Clone.ref_name`, and is tagged `(branch, version)` on the source table. Each `derived_from` entry of the clone's base record keeps the version and branch it pins, because the clone's own version expiry removes the transaction that says so: a later registration of it tags from the record, and a recorded root with no pin is refused (400), never admitted untagged. Its caller must
  hold `can_read_data` and `can_create_tag` on each source, asked in that order and in the order the clone reads through
  them (`table_bases.CLONE_RELATIONS`: the clone's owner reads the source's rows, and the model's `tagger`, who may
  tag, is no reader; owner 2026-11-09 on the tag rung: a reader would pin the owner's table), BEFORE the native register
  (`tables._require_clone_sources`), so a refused caller leaves no row, mark or claim: 403 code 15, and for a caller
  holding nothing on a source one sentence (`can_read_data required on <source root>`) whether a governed table is at
  the source's root or not, naming only that root ([[LH-436]]); 400 when the source no longer keeps that version, 409 code
  14 while a reclaim holds its history. Every door that ends the clone releases the tag BEFORE it ends the table's row
  (`base_registry.release_clone_sources`, `forget_base_record`), and keeps a tag while another table's row holds the
  location (a clone registered there since holds one of the same name); a deregister that cannot delete it answers
  503 PartiallyAppliedError with the location still held. While a tag stands, a destructive drop of the source refuses 409
  code 19 (`tables.destroy.require_no_clone_reading`), a destroying cascade removes each source after the clones it removes
  with it and refuses 409 code 19 while a clone outside it reads one of its tables (`clone_sources.destroy_order`), and
  the trash credentials door vends no session to delete a trashed source's bytes. **A failed end is finished by the
  record its door filed** (owner 2026-11-10, "Intent record"; ADR 0198's amendment of that day): each of the four doors
  ending a clone (deregister, a destructive drop, a namespace's destroying cascade, a warehouse cascade) files the
  clone's ending, a row of `rask.clone_endings` keyed by the digest of its decoded location and the filing token
  (revision 0017; `catalog.services.clone_ending_records`, `catalog.services.clone_endings`), naming its location, uuid,
  sources and whether its base record goes, in the transaction of its mark on the clone's row (a destructive drop and a
  destroying cascade through `destroy_table`'s `before_removal`, once every judgement has passed; a deregister and a
  warehouse cascade through `table_claims.mark`'s `then`), so a refused mark files none, and deletes it last; a door whose native
  call failed leaves it, since no describe tells the clone's row from a same-name registration's; a store that will not
  delete a tag leaves it standing, and maintenance's audit asks `GET
  /management/v1/clone-endings` and `POST /management/v1/clone-endings/{digest}/{filing}/finish` (rung
  `can_reclaim_trash`, as the trash doors; audited `clone_ending_finish`). The finish acts once a request's lease
  (`request_lease.LEASE`) has passed since the filing and no other finish has held it for less than that, both on the
  database's clock, and takes it over in one conditional `UPDATE` (`clone_ending_records.take_over`: the finish that
  loses answers 409 code 14), judged on the row holding the location as it reads it (`table_rows.at_path`):
  another table's, it releases nothing and leaves the ending (409 code 19); the clone's, marked residue by a destroying
  drop, it releases the tags (and, with no dataset left, ends what the clone held, its row included,
  `object_endings.end_a_destroyed_table`); the clone's, filed by its own registration, it releases the tags only where the
  clone's base record names fewer sources than the ending; the clone's otherwise (its door never removed it, or is still at work), it
  releases nothing and leaves the ending (409 code 19), removing it with nothing released only once the clone has stood
  a day past the filing (`STANDING_BOUND`); no row, it releases each source's tag and the base record where the bytes
  went, and deletes the ending last while it still holds it. A registration at a location where an ending stands is refused 409 code 14 once
  its row holds the location (`clone_endings.refuse_registration_while_ending`), so no finish can release a new clone's
  tags. No request ends a row another request's step holds: `table_claims.end` and `settle` land only on the row the
  request's own step is owed on (`owed_by`), so the register undo, the deregister, the warehouse cascade and the create
  and declare undos end only the row they marked; a drop ends nothing by name, and the trash's end
  (`object_endings.end_trashed`) ends the trashed table's row by its uuid; a table's `rask.data_directories` rows go
  with its row. The finish forgets a base record only where the door meant the bytes to go and no dataset stands there. No reader judges a clone gone (owner 2026-11-09). Measured on pylance 13.0.0, Lance itself commits a rewrite that loses or duplicates rows and an
  index naming a base or an empty directory, so the judge is what refuses them.
  **Provenance travels in the spec Context** ([[LH-225]]): the staged manifest's `rask.*` transaction properties name
  the run, `version/create` refuses a commit adding data under the run rule without a run and inputs, and the finalize's
  lineage event names the inputs at their versions. See the run-rule bullets under "rask's hierarchy layer".
- **A write's lineage event names the commit that write made, never a reopen** ([[LH-214]]).
  `lineage_deps.emit_committed_write` takes `readback` and `branch` with no default: a new write door passes the
  `CommitReadback` its write answered, which `tables.commits.commit_stamped` builds from the version it staged
  (`Landed.readback`) and which asks the store for nothing. `tables.versions.read_version_and_schema` opens a pinned
  version, for a commit whose transaction the catalog did not stage (`version/create`, `commit_reconcile`) and for the
  table an ExistOk create kept. A branch write also carries `lance.branchIdentifier`, the last
  uuid of pylance's `branch_identifier` chain, because a recreated branch restarts its numbering. Pinned
  by `tests/integration/test_a_write_event_names_the_commit_it_made.py`, which drives every branch door.
- **`version/delete` reclaims through `cleanup_old_versions(versions=[...])`, never the `dir` backend's raw
  manifest delete** ([[LH-206]], `maintenance.delete_versions`). Measured on pylance 12.0.0, the raw delete
  removes every manifest on `{0, -1}` (describe 200, the table unopenable), and a range ending at latest
  rolls the table back so the next append mints that number again. The door refuses any range
  that reaches the current version (400; ranges are end-exclusive), refuses a version a tag or a child
  branch pins (409, naming it), and judges every range before deleting any. The reclaim also removes data files only
  those versions referenced, so a version a registered clone reads is kept by the clone's tag (ADR 0198 §1): this door
  refuses it as it refuses any tagged version, `maintenance/run` exempts it as every cleanup exempts a tagged version,
  and the erasure's verification reports the tag as a `held` surface it never drops, which the clone's own end
  releases (`erasure._HELD_BY_A_CLONE`).
  **A ref written during a reclaim is held off by the table's history hold** ([[LH-308]], ADR 0176,
  `lakehouse.records.history_holds`). Lance reads tags and branches once per `cleanup_old_versions`
  (`cleanup.rs:472-511` at v13.0.0); measured on pylance 13.0.0, a tag created mid-cleanup named a deleted version in
  20 of 60 races and a branch could not be read in 9 of 60. So every reclaim (`maintenance/run`, `version/delete`, the
  erasure verification's step 3, maintenance's expiry pass while it deletes) and every ref write (`tags/create`,
  `tags/update`, `branches/create`, the erasure release's branch re-creation) holds the history,
  one row of `rask.history_holds` a hold, taken behind an advisory lock named by the table; holders of one kind share it, the other kind is refused 409 code
  14 (`DoorTable.history_held`), and a fenced expiry is `skipped="history_fenced"`, its table's pass tried again after
  `retrySeconds` (`table_pass._dataset_due_at`). A branch create (the create door,
  the erasure release's re-creation) holds the kind `branch`, which also excludes another branch create, so two creates
  of nesting names on one table take turns and each judges a listing no other create changes (ADR 0179, [[LH-413]]). A
  hold lapses 15 minutes after its last renewal on the database's clock; a holder renews every five while its work
  runs, and maintenance's expiry stops before its data-directory reclaim when its hold was lost (`Hold.lost`).
  Pinned by `services/catalog/tests/test_tag_and_branch_failures_carry_their_spec_code.py` and
  `tests/integration/test_no_reclaim_deletes_a_version_while_a_ref_is_written.py`.
- **An erasure is an obligation a bring-your-own job fulfils and the catalog verifies** ([[LH-493]], ADR 0163).
  `POST /management/v1/table/{id}/erasure` (owner rung) plans the predicate (400 with nothing recorded when Lance
  refuses it), disarms every ref and records the obligation (`catalog.services.erasure_obligations`, a row of
  `rask.erasure_obligations`: the predicate's SHA-256, never the predicate, `retain_days`, each ref with its head
  version then, the requester and a deadline, chart `catalog.erasure.deadlineDays`), answering 202; it commits no data.
  A job holding `writer` and `maintainer` deletes the subject by row id, drops every user index (a stock `drop_index`
  is a `CreateIndex` removing it) and compacts with deletions materialised, each commit judged at `version/create`, and
  rebuilds its indexes after the release. The drop comes before the compaction: a compaction rewrites a BTREE index it
  finds, and on a branch that inherited one pylance 14.0.3 commits the rewritten index naming the parent's base path
  while its files lie under the branch, which no reader can open and `version/create` refuses (measured 2026-11-17). `POST .../erasure/{obligation_id}/verify` (`can_maintain`) refuses a
  predicate whose digest differs (400) and another table's or a released obligation (409), then `erasure.verify`
  judges every head on bytes (`main`/`branch:<b>`, `compact:<ref>`, `index:<ref>` are what the job owes). It reads
  `CreateIndex` provenance only up to each ref's recorded head: a segment committed since is the job's own claim (a
  copied or crafted one could hold the subject's key) and is never proof (owner, 2026-10-15). It proves each clean
  head's segments BEFORE any reclaim (a reclaim deletes the transactions that prove them), drops the tags pinning the
  subject once every head is clean, reclaims each clean ref deepest first and verifies every retained version. Every predicate probe
  reads the data with `use_scalar_index=False`: measured on pylance 13.0.0, a BTREE rebuilt after the delete answers 0
  rows behind the deletion vector where the data answers 1. The obligation is released (digest wiped) only when every
  head is clean and every residual is held by `pinned_by` alone; else it stays open naming each open surface. The
  verification settles the row under its lock, so a released obligation never goes back to open and of two verifications
  at once one releases it. `GET /management/v1/erasures` lists them to `can_maintain` holders with `overdue`, a keyset
  read by deadline whose page token a malformed value refuses 400; nothing acts on a missed deadline.
  The job rewrites a branch head through branch commits (ADR 0164) exactly as it rewrites main. Pinned by `services/catalog/tests/test_an_erasure_is_an_obligation_the_catalog_verifies.py` and the
  stock job in `test_a_stock_client_commits_every_operation_through_version_create.py`.
- **An erasure is held until every table derived from its table holds an obligation following it** ([[LH-332]],
  ADR 0178, ADR 0183, ADR 0231). A table is derived when a commit writing it declared the source, or a table derived
  from it. The verification's step 5 (`catalog.services.erasure_derived`) walks the provenance rows downstream from the
  source's uuid, `rask.provenance_links` and `rask.provenance_declared` together (`provenance.derived_to_the_last`: one
  query a level, to the last table, each table once), so a table is named the moment its door declared it, whether its
  commit was announced or not, through `Database.read_blocking` from the verification's thread. A declaration whose commit
  did not land holds the erasure too, the safe direction. A release stays final: the commit
  reconciler's tick lists a late derived table (found after the release, first declared before it) in the
  obligation's `late_derived` and counts `catalog.erasure.late_derived`, which pages (`ErasureDerivedAfterRelease`). Each derived table is a
  `derived:<uuid>` surface: `followed` while an obligation recorded on it names this one in `follows`, directly or through
  a chain (`erasure_obligations.followed_tables`); `failed` while its row stands (live or in the trash) and none
  does, which keeps the obligation open, as an unreadable walk or row does; `held` once deregistered with a dataset
  still at the location provenance last saw it at and no other table's row there (`objectfs.is_lance_dataset_root`, at
  `base_refs.key_uri`), or destroyed with its bytes still waiting for the purge (a residue row), open until those bytes
  are deleted; `gone` once dropped with its bytes, or with no row and its last location held by another table's row
  (`table_rows.of_uuids` and `at_path`, read in the walk's one transaction). The source's predicate never judges a derived table. A reader is shown a derived table (its uuid, and its
  recorded name in the detail) only while holding `can_get_metadata` on it; the rest are counted in one `derived` surface, in the
  report and the obligation views alike (`erasure.shown`). Each tag the verification drops is announced as an untargeted
  `table_tag_deleted` control event naming the tag, the ref it pinned (`tables.versions.tag_event_ref`, the tag door's own) and
  the obligation, and listed in `report.untagged`. A `follows` naming no recorded obligation is refused 400. Pinned by
  `tests/integration/test_an_erasure_finds_every_table_derived_from_a_source.py` (the catalog's doors) and
  `services/catalog/tests/test_an_erasure_is_an_obligation_the_catalog_verifies.py` (the refusal, and the governed
  reader matrix).
- **An erasure's pins are released on a schedule, not on request** ([[LH-178]], ADR 0138). When a verification
  settles an obligation and `ErasureReport.pinned_by` is non-empty, the verification door writes the release under the
  obligation's id (`catalog.services.erasure_release`, a row of `rask.erasure_releases`) and owes one targeted
  `erasure_release_scheduled` per person (the obligation's requester, table owners) in the transaction that releases the
  obligation, and sends them once it commits. The `catalog-erasure-release` timer's tick reads what is due, the release
  attempted longest ago first, ends one whose location holds no object, and takes each over in one conditional `UPDATE` (a token and the instant on the database's clock; another tick's claim is taken over once a
  request's lease has passed) that answers the row as the last tick left it, plans from that row, and records the plan,
  advances and deletes it only while it holds it. It RECORDS each
  branch's recreate reference before deleting any, deletes the tags and the branch subtree leaf-first (re-read live,
  so a branch cut during the grace period goes too) and recreates it top-down from main's head. No door cancels or
  extends one, and protection does not block it (ADR 0150). With every head clean, what a settled release names is
  tags: a branch head standing on a residual's files would hold the subject itself. Pinned by
  `services/catalog/tests/test_erasure_releases_a_pinning_branch_after_its_notice.py`.
- `deregister` keeps bytes ON PURPOSE (external data); `drop` removes them. Neither leaves Lance
  orphans — but partially-failed writes and unpurged buckets do. **Each table's orphan check** finds them (owner,
  2026-11-09/10; ADR 0198's 2026-11-10 amendment): a task of its own per table (`maintenance.task.orphans.<uuid>`,
  `services/orphan_check.py`) that takes its table's claim (`table.<uuid>`, so never beside its pass), applies the
  pass's guards (the row at the location holds the task's uuid, `trash.keeps`, `governs`, a `__manifest` row), scans the main dataset
  (`orphans.scan_dataset`, with an age cut: a file not surely before the scan began reading is no finding), deletes
  the stranded `_transactions/` and `_deletions/` files the store's clock puts past
  `maintenance.orphanCheck.unreferencedGraceSeconds` (7 days, Lance's own grace for an unverified file) under the table's
  maintain-tier vend, unless the table's policy keeps its whole history ([[LH-642]], `orphan_check._delete_aged`), logs
  one `maintenance_orphan_check` line and counts `maintenance.orphans.checks` by `lance.maintenance.outcome`,
  `maintenance.orphans.removed` and `maintenance.orphans.stranded` (files past their grace the check could not delete,
  the catalog having withheld the vend; a file within its grace counts nowhere).
  Its next check rides the schedule's body (`Task.interval_hours`): stranded or undecided -> a day; every stranded file
  deleted (`reclaimed`), clean or only Lance-reclaimable -> twice its interval up to
  `maintenance.orphanCheck.ceilingDays` (30); excluded (a branch, MemWAL, an unsupported flag, files through a base,
  past 500 versions, `orphans._MAX_REFERENCED_FILES` referenced or `_MAX_LISTED_FILES` listed files) or an ungoverned
  bucket -> the ceiling; trashed or gone -> none;
  a failed read raises, so the worker retries. Its bound is its own (`orphanCheck.maxSeconds`, `Worker`'s
  `max_seconds_by_kind`). A table's pass holds its first check a day out (`TaskQueue.schedule_first`, refused while one
  is held; the audit holds a missing one the same way).
- **Three Lance file classes look like orphans and are not.** A scan that names any of them would
  drive a reclaimer into live data, and all three were found by running against a real estate, not by
  reading the layout doc: `_refs/tags/*.json` are TAGS, which PIN versions (`cleanup_old_versions`
  exempts tagged versions for that reason); `.lance-reserved` is a structural marker; and a large
  binary column's bytes live in `data/<data-file-stem>/*.blob`, a SIDECAR that `data_files()` does not
  name — the first live run called 29 MB of real page images reclaimable. Conversely `_transactions/
  *.txn` and `_deletions/` files ABOVE the listing floor (the earliest retained manifest) accumulate
  forever: `cleanup_old_versions` lists those two directories only up to the floor. `data/` and
  `_indices/` are listed past it (lance #8944 for `data/`, pylance 13.0.0), so an unreferenced data or
  index file is Lance's own to reclaim once it is 7 days old; `orphans._LISTED_PAST_THE_FLOOR_KINDS`
  classifies by that, and the orphan check deletes only the floor-bound kinds, past their grace ([[LH-642]]).
  The cost of #8944: a vended-credential writer that stages fragments and commits more than 7 days later
  loses them to the `cleanup_old_versions` a table's pass runs.
- A seed that writes tuples straight to OpenFGA makes projects no registry knows ("ghost projects"), so the
  repository ships none. `scripts/seed_estate.py` drives the real doors in
  hierarchy order — `POST /management/v1/projects` → `POST /management/v1/warehouses` → `POST /v1/namespace/{warehouse}${ns}/create`
  → `POST /v1/table/{warehouse}${ns}${table}/declare` → a project's roles and their assignees →
  `POST /management/v1/access/tuples` LAST — so every guard runs and a state that cannot be
  reached through the UI cannot be seeded either. A grant whose create failed is SKIPPED rather than
  written; writing it is exactly how a ghost is made.
- **The control-event vocabulary is a wire contract in three files.** `ControlAction` /
  `ControlObjectType` (`lakehouse/events/control_events.py`) reach the frontend through
  `docs/catalog-openapi.json` → `frontend/console/src/lib/api/generated/catalog.ts`. Adding an action
  without `make openapi` + `bun --cwd=frontend run gen:types:catalog` leaves the TS client unable to
  name an event the backend publishes, and CI's `openapi` gate (`dagger call openapi`, `make openapi-check`) fails on the
  regenerated spec's diff. Same for `TupleOrigin`
  (`lakehouse/governed/fga_writes.py`) — an origin string not in the Literal is a `ty` error, not a runtime one.
- Maintenance covers EVERY warehouse bucket, not a static list (#81): a table's pass runs only on a table in a bucket
  it governs, read per task (`table_pass.governs`, by the table name's first segment: a registered warehouse is judged
  by its status, so a deactivated warehouse's table is not governed even in a configured bucket; only the estate's own
  warehouse, which has no record, falls to `s3_bucket` + `MAINTENANCE_S3_EXTRA_BUCKETS`; a first segment naming no
  warehouse is not governed; a catalog database that does not answer decides nothing and the pass is tried again after
  `retrySeconds`), and a table's orphan check asks the same `governs`. The purge's
  maintained estate (`purge.maintained_roots`) and the release's roots (`trash_release.roots_read`) read the registry
  strictly (`warehouse_records.standing_warehouses`): a database that does not answer stops the step, since a root left
  out reads its live tables as gone — a bucket is created by an API CALL at runtime, so a config-time list goes stale by construction. The daily
  scan's storage walk reads the same registry (`_scannable_buckets`, a deactivated warehouse's bucket included),
  reporting an `IncompleteScan` rather than silently narrowing when it is unreadable. Residual: no multi-warehouse run against REAL object storage yet (#80).
- **Lance's cleanup leaves every non-root base alone, so maintenance reclaims a table's data directories
  itself** ([[LH-286]], `maintenance.services.base_reclaim`). `cleanup_old_versions` is ROOT-SCOPED: measured
  on pylance 13.0.0, after an overwrite of a table whose fragments sit on a data base, `cleanup_old_versions(older_than=0,
  delete_unverified=True)` removed every superseded version and none of the base's files (against
  `lance_docs/lance/guide/read_and_write.md:1497-1499`). The same root-scoping is what makes cleanup SAFE on a shallow clone (see
  `SUPPORTED_FOR_GC`). A data base is its tables' storage on the estate's store, reached under the catalog's own
  identity like a root (owner, 2026-10-24: Lance's default, "every base inherits the unscoped options",
  `lance_docs/lance/guide/object_store.md` § Per-Base Configuration); no base holds a credential of its own, so the native doors read it and the
  vend is direct. The expiry pass, after `cleanup_old_versions`, lists each directory the table's base record names
  as a `data` entry (a plain base, never a dataset root) and its manifest declares (the vend covers no other, and a create that
  lost its race leaves one the winner's manifest does not declare, kept until the table ends), subtracts every file any retained version of main or any
  branch references (a branch inherits the base under the same id and appends into the same directory, measured), and
  deletes what is left once it is older than Lance's unverified-file age, 7 days (`lance_docs/lance/guide/read_and_write.md:1633-1640`). It signs with the
  maintain-tier vend, which gets delete on the table's own data directories (`vending.VendableBases`), and the probe
  asks for that vend when a stranded file is past the age, so a table overwritten once still reclaims. A deleted row's
  bytes stay in its base fragment behind a deletion vector; the pass reports such fragments
  (`maintenance.base_fragments.holding_deleted_rows`) and the compaction gate keeps refusing the table, since
  `CompactionOptions` has no `target_bases` and a rewrite would move the rows into the root (owner, 2026-10-24). The
  trash purge deletes a dropped table's data directories after its root and before the catalog forgets its base record, and
  so does every catalog door that ends a table with its bytes (`lakehouse.records.data_directories`, one rule for
  which directories: a `data` entry on a plain base whose `rask.data_directories` row names the table's uuid,
  `data_directories.claimed_by`): a purging
  warehouse cascade (`warehouse_removal.detach_table` before the deregister, so a failed delete leaves the table for the re-issue;
  `warehouse_removal.forget_trashed` before the row) and a create's undo, in its own request and in the timer's (`name_steps`). A cascade keeping its bucket keeps the directories. Pinned by
  `tests/integration/test_a_data_bases_bytes_are_reclaimed.py`.
- **Maintenance never asks `stats.index_stats`** ([[LH-575]]). `index_health.user_indices` reads each index's segments off
  `describe_indices()` and each fragment's live rows off its manifest entry (physical rows less its deletion file's
  count), which equal `index_stats`' `num_unindexed_rows` and `num_indices` (measured on pylance 13.0.0 on a covering
  BTREE, a BTREE after an append, one whose unindexed fragment lost rows to a delete, and an IVF_FLAT after optimizes and
  after an append) and read no object. It leaves out a PQ index that covers nothing while the table holds under 256 rows:
  no optimize can train it yet (pylance 15.0.0).
  `index_stats` reads the index's own files under `_indices/`, which maintenance's store session is granted no read on,
  since they hold the table's values; and with two segments covering one fragment it commits index migrations, then
  crashes the process (measured on pylance 13.0.0). On 15.0.0 it answers for a JSON index too. A JSON index can only be
  built on a Binary/LargeBinary column holding real **JSONB**: raw JSON text bytes fail `InvalidJsonb` at
  `json.rs:456`, and a string column is refused outright at `json.rs:726`.
- **`lance_ray.compact_files` DOES NOT COMPACT — upstream, and only the distributed path.** Relevant to
  the bring-your-own rewrite job of LH-467: measured on lance-ray 0.5.0 + pylance 10.0.0, a distributed
  compaction of 4 fragments reports `compaction did not reduce fragments: 4->4`, while a distributed
  WRITE, INDEX and EVOLVE on the same cluster pass. MEASURED 2026-08-16 against the identical shape — 64 rows in 4 fragments of
  16, `data_storage_version="2.2"`, `enable_stable_row_ids=True`, evolved with `add_columns`, then
  `target_rows_per_fragment=32` — NATIVE `dataset.optimize.compact_files` reduces **4 → 2**. Same
  dataset shape, same option, opposite result, so Lance is not the defect. The job's call matches
  lance-ray 0.5.0's signature (`compact_files(uri, *, compaction_options, num_workers,
  storage_options, ...)`), so it is not misuse either. The upgrade study of 2026-10-12 reports the same result on lance-ray 0.5.0 + pylance
  13.0.0. Nothing tracks the upstream fix, and the lakehouse runs no Ray job of its own (ADR 0155), so
  no rask suite exercises it.
- **CHECK THE TRASH BEFORE TOUCHING BYTES — including when you are "only looking".** A table
  holding versions far older than the retention that no pass reclaims is almost always the F6(d)
  exclusion: a recoverably-dropped table (its `rask.governed_objects` row has `dropped_at`) is frozen until undrop or
  purge, because
  maintenance may not rewrite bytes someone can still restore, so its pass ends unrun
  (`maintenance_task_table_trashed`). Diagnosing that by hand-running `cleanup_old_versions(older_than=7d)` on one of them (done
  2026-08-16, on `bind86-bronze$converge-proof`) IS the destructive call the exclusion exists to
  prevent: it removed 5 versions / 7,567 bytes and destroyed time-travel to v1–v4 on an object that
  was still restorable. The latest version, row count, its tags and undrop all survived, so
  cleanup was working correctly — maintenance was right to decline and the operator was wrong to
  override it. Tags are not the check; the trash is.
  **Every maintenance writer reads the trash itself** ([[LH-449]]), from the catalog's database on maintenance's own
  credential (`Database.read_blocking`); a read the database does not answer decides nothing and the pass retries. A table's pass asks `trash.keeps` by the task's
  uuid before it opens anything, and a table the trash keeps gets no pass and no next time, its branches with it
  (`table_pass.run_table_pass`, ended `trashed`), its own trash task deciding what follows. A table's orphan check asks
  the same `trash.keeps` before it opens anything, and a trashed table is checked no more, so the check never deletes
  from a trashed table. The vend door's describe is not this gate:
  a Lance commit is a put-if-not-exists on the store, so a writer holding any credential could commit.
  The storage walk (`reconcile._trashed_keys`) and the trash purge compare a row's location as the path it decodes to
  (`base_refs.decoded_path`, [[LH-318]]): a row holds the location `describe_table` answered, which
  percent-encodes a registered location (`…/r%C3%A4ksm%C3%B6rg%C3%A5s`), while discovery lists the decoded
  directory the store keeps (`…/räksmörgås`) and an event names the encoded one.
  **Every other maintenance reader of a location the catalog records reads it the same way** ([[LH-319]]). A
  location maintenance holds is a store key, compared as listed: discovery's, the `__manifest`'s, and a table task's,
  whose pass finds the table's row at the task's location (the row's own path, or a write event's `dataSource` URL;
  `maintenance.services.naming.row_at`, and `StoreEvents` and `Arrivals` read the row holding a store key or an
  announced location the same way, `table_rows.at_path`) and
  then holds that location as Lance opens it, a `%` of its key escaped (`table_pass.held_location`), so its table id,
  policy, cadence stamp and vend check are every reader's own; a call to the store itself takes the place literally
  (`lakehouse.table_paths.store_place`). A location the catalog recorded is a URL, read once as the key it decodes to. That covers:
  - the purge, which reclaims a trashed table under the key its row's location decodes to and the `.lance-reserved` marker
    pylance 13 writes under the spelling, both from `lakehouse.table_paths.spellings`, deleting by key
    (`lakehouse.storage.stored_objects.list_under`/`delete_objects`, no directory marker written) with `_versions/` last (measured over moto: `…$r%C3%A4…/.lance-reserved`
    beside data at `…$räksmörgås/`);
  - the reconciler's trash set and the location the vend door answers (`credentials`); a table's policy is found by
    its uuid and its namespaces' uuids (`maintenance_policies.governing_policy`, [[LH-523]]), never by a path;
  - the tombstone probe (`purge.objects_held`), and the compaction gate's root probe.

  The purge deletes everything under the table's root by key, its own branches' `tree/` with it; a trashed table a
  registered clone reads keeps its bytes, since the catalog vends no session to delete them while the clone's tag
  stands on it (`trash_reclaim.clone_refusal`, ADR 0198 §1). On a local `file://` root pyarrow decodes the
  URL itself, so only an S3 store shows a reader that compares spellings.
- **A table's maintenance run is emitted only when expiry does MATERIAL work.**
  `expiry.py::_did_material_work` gates the `expire_versions` emit, and its `lance.audit` record, on
  `old_versions_removed` or `base_files_removed`, so a correctly-idle estate records nothing — deliberately, since a
  pass after every commit would otherwise flood the graph with no-op runs. Consequence for verification: a stamped
  dataset does NOT produce a `(:Run)-[:WROTE]->(:Dataset)` node just by being written and passed; a pass that removed
  no version and no base file emits nothing, which is the gate behaving correctly, not a defect.

  **MAINTENANCE NAMES A DATASET BY `__manifest` ALONE** ([[LH-520]], `maintenance.services.naming.TableIds.table_of`):
  the row whose location it is, or whose table it is a branch of. It parses no name out of a path and reads no
  `lineage.dataset_id` stamp. A dataset no row names is refused `unnamed` by its table's pass (`table_pass._unnamed`:
  reported by its location, never expired or vended), checked by no orphan check (`unnamed`), and reported by the reconciler as an
  `UnregisteredDataset` by location.

  **A DERIVED TABLE INHERITS ITS UPSTREAM'S `lineage.dataset_id` UNLESS THE STAMP DROPS IT.** No maintenance reader
  names a dataset by it, and `lineage.dataset_id` is schema METADATA, which survives `set_column` / `append_column` /
  `drop_columns` — so a table derived from another declares its upstream's id unless something re-declares it
  (measured 2026-09-09: a derived table's compactions and FAIL events were filed against its upstream's node). The
  catalog re-declares it on every table it writes (`catalog.core.provenance_stamp.declare_dataset_id`, which DROPS an
  inherited id when none is given). When
  you check a declared-id chain, ask not "is an id stamped" but "whose uuid, on the table that derived it": the catalog
  stamps the uuid its row holds, never the name (`tables.creation._named_by_its_uuid`, ADR 0173 §10).

  **EVERY TABLE IS WRITTEN THROUGH THE CATALOG, and the writer is the user's pipeline** (ADR 0154, ADR 0155): a table
  is a `table:` object with a record and ownership tuples from its first row, and the catalog announces every committed
  write on lineage. Moving rows between tables runs on the user's own compute and orchestrator; the
  lakehouse runs no stage. **Marking a version ready is the pipeline's own tag** (ADR 0212): the catalog serves no
  gate, publish or promotion. A pipeline tags the version it vetted through the spec's tag doors (`tags/create`,
  `tags/update`, at `can_create_tag` / `can_update_tag`, which an owner or a `tagger` holds), under any name; the tag
  doors refuse only `rask.clone.*`, the tag a registered clone holds on its source (`tags._refuse_a_catalog_tag`). A
  governed row needs no column (C9, [[LH-477]]): the platform names none.

  **`register_table` is the door for bytes written outside the catalog's own doors.** It turns written
  bytes into a `table:` object, seeds ownership tuples (it asks `can_register_table` on the parent, the modifier's,
  above a create's `can_create_table`, and then on the warehouse, whose `registrar` or modifier holds it, because the
  files may lie anywhere in its bucket: `rungs.register_warehouse_rung`, `Write.also`, [[LH-643]]), and every governed path (protection, trash,
  credential vending, the FGA doors) keys off that object. It needs no warehouse, so it works in the
  RESERVED bucket — while the WAREHOUSE route over that bucket is refused: `POST /management/v1/warehouses
  {bucket: lance-catalog}` answers **400 "bucket 'lance-catalog' is reserved platform storage …"**
  (`catalog/api/v1/endpoints/warehouses.py`, `settings.reserved_bucket_set`). The reason is the disclosure
  the claim would create: an estate admin's `adopt_bucket` takes over an unmarked existing bucket
  (`provision_bucket` admits a standing bucket only under its warehouse's mark, the bucket tag `rask.warehouse`,
  [[LH-633]]), so the claim would make that project the bucket's owner, and let **a later project-policy set govern
  every tenant's data in the shared catalog bucket**. The reservation is `reserved_bucket_set`
  (`catalog/core/config.py` — the catalog root, the control/registry root, every approved multi-base data bucket, and
  `LANCE_RESERVED_BUCKETS`), and the warehouse create refuses it (`warehouses.py`); a project's policy governs the
  warehouses its rows name, so with that refusal none reaches platform storage. A dataset in
  platform storage that needs retention or protection gets a platform-level mechanism or moves into a
  tenant warehouse, never a warehouse over the reserved bucket.
- **Five things live in a Lance dataset that a manifest scan does not reach.** Branches (`tree/`),
  multi-base files (`base_paths`), MemWAL shards (`_mem_wal/` — WAL + SSTable datasets, and the spec
  warns that GC'ing WAL files WEAKENS writer fencing, since fencing detects a stalled writer by a
  put-if-not-exists COLLISION), data overlays (`data/overlay-*.lance`, referenced from
  `DataFragment.overlays` not `data_files()`), and blob sidecars (`data/<stem>/*.blob`). The first
  four are REFUSED by `maintenance/services/orphans.py`; refusing overlays is what feature flag 64
  requires, not a shortcut. Overlays ARE writable on pylance 9.0.0 via `LanceOperation.DataOverlay`; pylance just refuses to reopen the
  result, which is why the refusal is driven by the feature flags rather than by that seam.
- **A dataset's files do not necessarily all live under its prefix.** A named BRANCH is a whole
  parallel dataset under `tree/{branch}/` (its own `_versions`/`_transactions`/`_deletions`/
  `_indices`; branch names may contain `/`), and `lance.dataset(uri)` opens only the MAIN branch. A
  SHALLOW CLONE's data resolves through the manifest's `base_paths[]` to another dataset root
  entirely (feature flag 16). Any "list the prefix, subtract what is referenced" logic reports both
  as garbage. Branches are caught by the `tree/` directory probe; base_paths by TWO checks, and both
  are needed — the consequence (a referenced path not present locally) plus the MANIFEST FLAG.
- **A branch's directory holds only that branch's files, and that is rask's rule, not Lance's**
  ([[LH-203]], `lakehouse.lancekit.branch_layout`). The format joins the name verbatim, so `a/b`
  lives inside `tree/a/` and `a/_versions` inside `a`'s own version directory, and Lance reads
  whatever lies under a branch's directory as that branch's (measured on pylance 12.0.0: a reclaim of
  `a` deleted `a/_versions`'s manifests; deleting `a/_versions` deleted `a`'s history). So the create
  door refuses a layout segment (400) and a name that nests with an existing branch (409, code 19); a
  branch-maintain vend grants only `tree/<b>/{_versions,_transactions,_deletions,_indices,data}/*`
  and a branch-write vend only what a commit stages under `tree/<b>/` (`table_layout.WRITER_PUT_GLOBS`);
  delete goes through nested branches deepest first, announcing each it removes as `table_branch_deleted` with its
  incarnation ([[LH-413]]), refused whole (409) when a branch outside them is
  forked from one; every reclaim (expiry's `nested_branch` gate,
  `maintenance/run`, `version/delete`) refuses a branch with another inside it; and a table's pass lists its
  branches from its refs (`table_pass._datasets_of`, `branches.list()`), never by walking `tree/`.
- **A deleted branch is hidden whole until its deadline** ([[LH-429]], ADR 0229, ADR 0230 [[LH-619]]). Where the table's
  warehouse keeps drops for a while (its delete profile, else `LANCE_TRASH_GRACE_DAYS`), `branches/delete` writes a row
  of `rask.hidden_branches` (`catalog.services.hidden_branch_rows`, a child of the table's `rask.governed_objects` row
  under `ON DELETE CASCADE`) owing the hide and holding the reference file's text, tags the version the branch was cut
  from (`rask.trash.<digest>`, refused at the tag doors as `rask.clone.*` is), deletes the reference file, and only then
  clears the row's step (`tables.hidden_branches.hide`; the file's name is `branch_layout.ref_file_name`). Lance's own
  delete removes `tree/<branch>/`, and a branch recreated where it was cut holds none of its commits; without the tag
  the parent's cleanup deletes files the hidden branch reads (both measured on pylance 14.0.3; the format says nothing
  of a directory without its reference file). A hidden branch has no reference file, so Lance refuses its checkout
  ("Ref not found", measured on pylance 15.0.0) wherever a door opens it (404 code 22), and a create under its name,
  around it or inside it answers 409. A branch it was cut from is not deleted meanwhile (409 naming it). `POST
  /management/v1/table/{id}/branches/restore` (`can_drop`) claims the rows in one statement (owing nothing, inside the
  deadline) and puts each back with each hidden branch inside it. `POST /management/v1/table/{id}/branches/deleted/list`
  (a metadata read, by its last segment) lists the rows owing nothing inside their deadline, with the cut point and the
  deadline and no person's id ([[LH-603]]), and answers as `grace_days` how long a branch deleted now is kept, 0 where it
  is deleted for good. The `catalog-branch-trash` timer (`catalog.api.branch_trash`) completes or
  undoes a step a request left owed past its lease (`hidden_branches.settle`), then deletes each row past its deadline
  with Lance's own branch delete, under the table's history fence for hidden-branch work (`hidden_branches.purge`),
  which excludes every other holder, a reclaim included. An undrop
  returns a table's row to a live object's instead of deleting it, so its hidden branches stay; the table's ending
  deletes them with its row. `?purge=true` on the delete destroys at once, and `catalog.branchTrash.enabled=false`
  (`LANCE_BRANCH_TRASH_ENABLED`) makes every branch delete final without touching the table trash ([[LH-604]]).
  Recording an erasure deletes every hidden branch of the table at once (`hidden_branches.purge_all`), and until its
  release has run a branch delete on that table destroys and no restore is served
  (`erasure_release.in_flight`, one read of both tables); a deregister purges them too, and answers 409 while maintenance reclaims
  the table or a branch step holds its history. A hidden branch's `table_branch_deleted`, and its
  `table_branch_created` with `restored: true`, is owed in the transaction of the row write that makes it true
  (`hidden_branches.Telling`, `rask.events_owed`), whoever writes it (a door, the timer, an erasure or a deregister),
  named on the loop before the step enters the threadpool. Pinned by
  `tests/integration/test_a_deleted_branch_is_kept_whole_until_its_deadline.py`.
- **A tag names a version within ONE branch's history, so no reader takes its version alone** ([[LH-284]]). A tag
  file records `branch` beside `version` (`lance_docs/lance/format/table/branch_tag.md` § Tag File Format), branch
  histories are numbered independently, and pylance's `tags.get_version` answers the version alone (measured on pylance
  13.0.0: a tag on `("work", 3)` answers 3). Every catalog reader resolves a tag through `tables.refs.tag_reference`,
  which reads both. DescribeTable refuses a tag on a branch with the code `branch` gets (406, code 0), since
  DescribeTableResponse has no field to name the branch. Pinned by `tests/integration/test_moto_s3.py::test_describe_at_tag_resolves_via_the_catalog`.
- **The manifest's feature flags ARE reachable, and they are the refusal gate (#64).**
  `packages/lakehouse/src/lakehouse/lancekit/features.py` reads
  `reader_feature_flags`/`writer_feature_flags` as varints at
  protobuf fields 9/10 of `LanceDataset._ds.serialized_manifest()` — pylance exposes neither field
  but its own pickle path uses that blob. The masks live in `lakehouse/lancekit/features.py` because `services/maintenance`
  and `catalog/services/maintenance.py` both consume them, and a mask widened for one must not silently
  widen for the other. Measured on pylance 9.0.0: plain `(0,0)`,
  `delete()` `(1,1)`, `enable_stable_row_ids` `(2,2)`, `add_bases`/`shallow_clone` set 16, a committed
  `LanceOperation.DataOverlay` sets 64.
  **TWO GATES, NOT ONE, each asked per verb.** `describe_gc_unsupported_flags` against
  **`SUPPORTED_FOR_GC` (= `SUPPORTED` | 16)** gates version reclamation: maintenance's expiry pass and the catalog's
  `maintenance/run` (`require_reclaimable`; a version a registered clone reads is kept by the clone's tag, ADR 0198
  §1). `describe_compaction_unsupported_flags` gates
  compaction alone: the due list will not list a table it refuses, and `version/create` refuses a client's `Rewrite`
  through `require_compactable` (the evidence gate). So flag 16 is NOT refused outright: such a dataset is still
  expired, because root-scoped operations are safe on a shallow clone while compacting one silently materialises the
  base into it. The ORPHAN scan keeps the narrow flags-only `describe_unsupported_flags`/`SUPPORTED` mask, where the
  refusal is genuinely required. The cost of a blanket flag-16 refusal was measured: 17 of the estate's datasets were
  refused, exactly the ones with fragments and version history, so maintenance did no work on them at all.
  **The COMPACTION gate asks about the BASES, not about the flag — it is the one gate here that is not
  flags-only.** Refusing every flag-16 dataset was still over-broad by exactly the shape of a table with
  one external blob prefix: `initial_bases` registers ONE external
  blob prefix via `initial_bases`, which sets 16 while every data file stays under the dataset's own
  root — measured on pylance 10.0.0, compacting that is a merge and nothing more (4 fragments -> 1,
  9,445 -> 14,366 bytes locally, base byte-identical, 20/20 payloads still resolving). Refused anyway,
  the estate's most-fragmented tables accumulated fragments forever while maintenance reported clean
  passes (`fragments_removed_total=0` over 785 ticks). `features.gather_compaction_bases` therefore
  takes THREE readings and `describe_compaction_unsupported_flags` weighs them; it permits only when
  all three say no, and **every unknown refuses**:
  1. `BasePath.is_dataset_root` — the manifest's self-report. A true positive and a useless negative:
     it is what the base's writer declared (`shallow_clone` sets it; `add_bases` writes its caller's value,
     measured on pylance 13.0.0), so `add_bases` pointed at a live Lance root may report False. A gate reading this bit alone (the earlier, never-wired attempt) waves the
     clone shape through.
  2. **The object store's own answer** — `objectfs.is_lance_dataset_root`, i.e. does `<base>/_versions/`
     exist. Ground truth, and the load-bearing signal.
  3. `DataFile.base_id` — is OUR data living over there. The only signal that catches
     `write_dataset(..., target_bases=[...])`, where the base is a dataset root by neither reading yet
     compaction pulls the files home (measured: local root 3,540 -> 5,991 bytes, the base's three
     files orphaned).
  A registered-but-unused bare prefix may be compacted (`add_bases` at an empty prefix); the "the next
  write may land under that base" worry is answered by reading (3) again at the next commit, not by
  refusing today.
  A table the compaction gate refuses is left off the due list, logged `maintenance_compaction_not_due_refused_layout`
  at DEBUG (`due.compaction_due`). A pass reports each refusal of its own on the dataset's `maintenance_dataset_outcome`
  line and counts it on `maintenance.datasets.refused` by `lance.maintenance.refused_by` (`table_pass._record_dataset_metrics`) — never
  inside `error` or `skipped`.
  **The ORPHAN scan stays flags-only, and that is not an oversight.** Its own consequence check cannot
  stand in for the flag: `add_bases` registers a base no `DataFile` resolves through yet, every
  `base_id` stays `None`, and the scan passed such a dataset as `checked=True` with orphans named. A
  scan that names live data as garbage is a different and worse failure than a rewrite it declined.
  Flag 64 was only ACCIDENTALLY safe: pylance refuses that open itself, and the untyped `open:` error it produced is exactly what
  a pass's lineage layer drops as noise (`table_pass._lane_of`). Widening `SUPPORTED` is a deliberate edit — it is a
  whitelist, so a pylance upgrade adding a legitimate flag silently stops maintaining every dataset
  that sets it, which is why the refusal counter has to be loud. **A clone's SOURCE is held by a tag, not a flag**
  (ADR 0198 §1): compacting the source and cleaning up after it deletes files only the clone references (reproduced),
  and the source's own manifest carries no flag, so no per-dataset check can see it. The tag a registered clone holds
  on the version it reads keeps those files, since cleanup exempts a tagged version (measured on pylance 13.0.0,
  `lakehouse.records.clone_sources`); a clone never registered keeps its own tag through the tag door, as Lance's contract
  asks.
- **A namespace is a `__manifest` ROW, not a directory** (the `dir` impl the chart runs —
  `LANCE_REST_IMPL=dir`). Only a TABLE materialises a directory. Any scan that enumerates namespaces
  by listing directories silently returns `[]` on every real estate — which reads as "checked and
  clean". The reconciler's `unreachable_namespaces` (a top-level row on a root that does not serve the warehouse it
  names, so no name reaches it; reported, never gating the purge) reads each root's `__manifest` rows for that reason.
- **`__manifest` is the catalog's to reclaim, and its connections are why** ([[LH-251]], ADR 0185). Every namespace
  operation rewrites a root's index whole as a new version, and the backend's rewrite skips `lance.auto_cleanup.*`, so
  nothing but the `catalog-manifest-reclaim` timer (`catalog.api.manifest_reclaim`) bounds it: Lance's own
  `cleanup_old_versions(older_than=catalog.manifestReclaim.retainSeconds)` on the catalog's root and every registered
  warehouse's. A root it keeps failing on pages (`CatalogManifestReclaimFailing`, counted on
  `catalog.manifest_reclaim.failed`, whose log line names the root). Maintenance never touches it: a pass runs on a table a row holds, and `discovery` skips `__` directories. A `dir` connection reloads by
  probing only the version after the one it holds (lance v13.0.0 `DatasetConsistencyWrapper::reload`), so a reclaim
  that removed that successor would leave the connection answering `InternalError` for good (measured); that is why
  `NamespaceConnections` builds a connection again once it is a quarter of the retention old. Never run a cleanup on an
  index with a shorter `older_than` than the chart's retention, and never by hand on a live root. The catalog sets `dir_listing_enabled=false`, so a table is a row of its root's
  `__manifest` and nothing else: left on, the backend also reads every `<name>.lance` directory at a root as a table of
  the root namespace (measured on pylance 13.0.0, [[LH-295]]). It sets
  `inline_optimization_enabled=false`: the spec's three indexes cost store requests on every create and describe at
  estate scale (measured over moto).
- **A warehouse's root is read once per request and never cached across requests**
  (`dependencies._resolve_warehouse_root` keeps it on `request.state`): its record and status are read live, so a
  deactivation or a delete is in force from the next request on every replica, and no control event evicts anything.
  The chart couples no catalog replica count to `catalog.controlEmit`. `GET /management/v1/events` reads the control
  topic's stream by sequence (`lakehouse.events.bus.Bus.read`), its cursor the stream's sequence, so any replica answers any
  poller and the Service balances every request (ADR 0216).
- The `\Z`-anchored `CONTROL_ID_RE` (`catalog/core/identifiers.py`) is the ONE id-shape rule: Python's
  `$` also matches before a trailing newline, so a `$`-anchored copy would admit `"acme\n"`.
- Credential-level tenant isolation IS attacked since #74: `services/catalog/tests/test_vending.py` evaluates
  the cross-tenant read/write against the session-policy document the vendor really builds (IAM
  semantics, per tier, with two negative twins — B still reaches B's own table, and a read-tier
  credential cannot write its own), and `tests/e2e-py/test_credential_isolation_e2e.py` drives the
  real attack with vended credentials at table scope (LIST and PUT against a sibling table in the same
  bucket, and a read-tier PUT into its own table; env-gated — the CI half is #84). The offline
  half deliberately mocks no store: moto does not enforce inline session policies. Byte-placement
  isolation stays proven by `test_warehouse_routing.py` / `test_warehouses_e2e.py`.
