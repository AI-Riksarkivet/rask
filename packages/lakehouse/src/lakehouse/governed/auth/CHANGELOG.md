# Authorization model changelog

One entry per change to `model.fga` that matters to a store holding tuples, newest first.

`MODIFIES_TUPLES` says whether the change rewrites or removes tuples already in a store, and `ADDS_TUPLES` whether it
writes new ones. When both are `FALSE`, deploying the catalog's image is the whole migration: its boot publishes the
model, and the new model reads every tuple as it stands.

A change that rewrites, removes or adds tuples ships the code that does it, and asks no operator for a step at a door:

- Add a `TupleMigration` to `MIGRATIONS` in `tuple_migrations.py`, after the others: an id never used before, the
  heading of the entry here as its `model_change`, and a function that keeps the rules that module states.
- Name the migration's id in the entry, under `Tuples:`.
- Add the old shape to the store in
  `packages/lakehouse/tests/test_a_model_change_brings_the_stores_tuples_to_its_shape_once.py`.

The catalog's boot runs, in order, each migration the store does not record, after it publishes the model and before it
serves. It records each one that ran to its end as an `estate#tuple_migration` tuple. A migration that lacks an input
is not recorded, and the ones after it wait until a boot supplies the input.

To check an estate, read the catalog's log and the root's `tuple_migration` tuples at the tuple door:

- `openfga_tuple_migration_ran`: a migration ran, one line each.
- `openfga_tuple_migration_step_skipped`: a migration lacked an input. `waiting` lists the ones held back behind it.
- `openfga_tuple_migrations_current`: logged at each boot.

## 2026-12-26: a project is seen by whoever sees something in it

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     TRUE
```

- **Added:** `child` on `project`, the inverse of a warehouse's `project` tuple, and `can_get_metadata` on `project`. A
  member, `role_creator`, `modifier` or `describer` of the project holds it, and so does whoever sees an object in one of
  its warehouses. It confers nothing on what the project holds.
- **Added:** `visible_from_above` on `project`, `warehouse` and `namespace`, the part of `can_get_metadata` that no grant
  beneath the object gives. It is computed, so no tuple names it, and who holds `can_get_metadata` is unchanged by it.
- **Why:** somebody who may read one table could not open the page of the project it is in. And to refuse
  `can_get_metadata` on a container, OpenFGA read everything beneath it, so the services ask `visible_from_above`, and
  then for the containers the caller sees.
- **Tuples:** `2026-12-26-a-project-names-its-warehouses` writes `warehouse:<id> child project:<p>` for each
  `project:<p> project warehouse:<id>` that lacks it. It took 4.5 s on a store of 100,000 tuples.
- **To do:** while the new release rolls out, a pod of the release before it can still make a warehouse without the
  `child` tuple. The project is then not shown to whoever holds something in that warehouse alone. The next drift report
  lists it under `untenanted_warehouses`, and `POST /management/v1/grants/tenancy/rebuild` writes it, which the audit asks
  for itself where `maintenance.tupleRebuild` is on and `maintenance.tupleRebuildDryRun` off. A warehouse deleted by such a
  pod, or while the migration runs, can leave its `child` tuple on the project, which no report names. It shows nobody
  anything unless another project makes a warehouse with the same id: whoever sees something in that one is then shown
  this project too. `DELETE /management/v1/access/tuples` takes it back, and so does the project's own delete.

## 2026-12-25: a rung asks its parent once

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Changed:** on `namespace`, `table` and `materialized_view` an `_effective` relation names the grants above it on the
  same object, where it read their `_effective` relations, and `manage_grants`, on `warehouse` too, reads the grant
  `owner`. Every question about a user or a role is answered as before: what those relations add from the parent, the
  relation's own `from parent` holds already.
- **Why:** each relation asked the parent again, on every level. Refusing `can_get_metadata` on a table three namespaces
  deep took 965 reads of OpenFGA's datastore and takes 67.
- **Tuples:** none.

## 2026-12-22: `RegisterTable` also asks a right on the warehouse, and `registrar` is its rung

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Added:** `registrar` and `registrar_effective` on `warehouse`, granted through `can_grant_registrar`. Every modifier
  of the warehouse holds it. It lets nobody see, read or write anything by itself.
- **Changed:** `can_register_table` on `warehouse` reads `registrar_effective`. `RegisterTable` asks it beside
  `can_register_table` on the namespace, which still reads `modifier_effective`.
- **Tuples:** none.
- **To do:** who registers tables as a modifier of a namespace alone needs `registrar` on its warehouse.

## 2026-12-22: a role has owners

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Added:** `owner` on `role`, a stored relation that names people and never a role, and `can_manage_owners` and
  `can_update` on `role` (each `security_admin from project`), which the owner doors and the description door ask.
- **Changed:** `can_manage_assignees` and `can_read` on `role` are also held by its `owner`.
- **Removed:** `can_get_protection` on `table` and `namespace`. `GET …/protection` asks `can_get_metadata`, as the labels
  and the contract do, so whoever sees an object reads whether it is protected and who protected it.
- **Tuples:** none. A role that stands has no owner until a project's security admin names one; the create door writes
  one for the person who makes a role. No stored tuple names `can_get_protection`, which was computed.

## 2026-12-22: `namespace#can_update_properties` is removed

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Removed:** `can_update_properties` on `namespace`. No door asked it: no operation changes a namespace's properties.
- **Tuples:** none. It was computed from `writer_effective`, so no stored grant names it and none changes.

## 2026-12-22: `tagger`, `security_admin` and `role_creator` are granted at the access doors

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Added:** `can_grant_tagger` on `warehouse`, `namespace` and `table` (`manage_grants`, or `tagger` held with
  `pass_grants`), and `can_grant_security_admin` and `can_grant_role_creator` on `project` (each `admin`). The access
  doors and a declared grant now hand out these three rungs.
- **Tuples:** none. A tuple written earlier at the raw tuple door can also be revoked at the access door, by whoever
  holds `can_revoke_grant` there. On a project that includes a `security_admin`.

## 2026-12-11: a store records the tuple migrations it has run

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     TRUE
```

- **Added:** `type tuple_migration` and `estate#tuple_migration`. No permission reads them.
- **Tuples:** the catalog's boot writes one `tuple_migration:<id>#tuple_migration` tuple on the estate root for each
  migration the store has run to its end, the one in the 2026-12-03 entry included. The raw tuple door refuses to write
  or delete `tuple_migration` and `admin_revision`.

## 2026-12-11: a `creator` rung, register above create, and the warehouse's policy verbs

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Added:** `creator` and `creator_effective` on `warehouse` and `namespace`, granted through `can_grant_creator`. A
  creator creates tables and namespaces in its container and beneath, and sees those containers. It sees, reads and
  writes no table it did not make.
- **Added:** `can_register_table` on `warehouse` and `namespace`, held by a modifier. `RegisterTable` asks it in place
  of `can_create_table`.
- **Added:** `can_skip_recovery_window` on `warehouse`, `namespace` and `table`, and
  `can_override_descendant_protection` on `warehouse` and `namespace`, all held by the warehouse's owner alone. A drop
  with `purge=true` asks the first where the warehouse keeps a recovery window. A cascade with `force=true` asks the
  second when it meets a protected descendant.
- **Added:** `estate#can_adopt_bucket`, held by the estate's `owner`. A warehouse create that takes over a bucket with
  no warehouse's mark asks it.
- **Changed:** `can_create_table` and `can_create_namespace` read `creator_effective`. Every writer still holds them.
- **Tuples:** none.
- **To do:** a writer that registers tables needs `modifier` on the namespace. A modifier that purges inside a recovery
  window, or forces a cascade over protection, needs `owner` on the warehouse.

## 2026-12-07: `operator` is the declaring identity's role, and it declares projects

```text
MODIFIES_TUPLES: TRUE
ADDS_TUPLES:     FALSE
```

- **Changed:** `estate#operator` takes a `user` only. A role's assignees cannot hold it, and the estate's `admin` does
  not hold it by being admin.
- **Changed:** `estate#can_create_project` is held by the estate's `admin`, and an `operator` loses it.
- **Added:** `estate#can_declare_projects`, `can_declare_warehouses`, `can_declare_roles` and `can_declare_grants`, each
  held by `operator`. The project doors ask `can_declare_projects` for a create with `managed_by: git`, and for the
  read, protection, delete and release of a project that git declares.
- **Tuples:** no tuple migration. The declaration converge revokes `operator` on the root from every holder that the
  estate's declaration (`lance.fgaEstateRoles`) does not name, and announces each revoke. The raw tuple door refuses to
  write `operator` on the root.
- **To do:** give an account that held `operator` to create projects the estate's `admin`. The chart declares `operator`
  for the operator's ServiceAccount when `operator.enabled` is set.

## 2026-12-03: the decision door's governance probe is removed

```text
MODIFIES_TUPLES: TRUE
ADDS_TUPLES:     FALSE
```

- **Removed:** `estate#governance_prober` and `estate#can_probe_governance`, with the decision door's `governed` and
  `locate` routes that asked them. `check` and `list-users` remain.
- **Tuples:** migration `2026-12-03-lineage-account-leaves` deletes `governance_prober` on the estate root from every
  holder, and `decider` there from the release's former lineage ServiceAccount (`<release>-sa-lineage`). Another client's
  `decider` stays. If the lineage account's `decider` stayed, anyone who may create a ServiceAccount in the release's
  namespace could create that name again and hold it.
- **To look for:** the catalog derives the lineage account's name from its own (`<release>-sa-catalog`) in
  `LANCE_OWN_ACCOUNTS`. Without it the boot logs `openfga_tuple_migration_step_skipped` and the migration stays
  unrecorded. The migration needs an OpenFGA that deletes a tuple whose relation the model does not define, as v1.18.3
  does. On one that refuses, the new catalog pods fail to start while the previous release keeps serving.

## 2026-11-23: a describer sees without reading, and a modifier runs the lifecycle without granting

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Added:** `modifier` and `describer`, with their `_effective` twins, on `warehouse`, `namespace` and `table`, and both
  as rungs of a `project`, where one grant covers all its warehouses. The ladder is owner > modifier > writer > reader >
  describer. `can_grant_modifier` and `can_grant_describer` hand them out; on a project they are its `admin`'s.
- **Added:** `can_review_access` on `table` and `namespace`, held by an owner or a grant manager. The doors that list,
  probe and graph access ask it, where they asked `can_drop` and `can_delete`. A modifier does not hold it.
- **Changed:** `can_get_metadata` reads `describer_effective`, and `visible_below` counts a stored `modifier` or
  `describer`. `can_be_notified` stays the reader's.
- **Changed:** these read `modifier_effective`, where they read `owner_effective`. On a table: `can_drop`,
  `can_set_protection`, `can_get_protection`, `can_label`, `can_set_contract`, `can_deregister`, `can_create_branch`,
  `can_restore`, `can_create_tag` and `can_update_tag` (the last two stay a tagger's too). On a namespace: `can_delete`,
  `can_set_protection`, `can_get_protection` and `can_label`. A modifier is also a maintainer and a writer.
- **Unchanged:** `manage_grants`, `pass_grants`, `can_revoke_grant`, `can_read_assignments`, `can_move` and
  `can_classify`.
- **Tuples:** none. Every existing grant keeps what it opened and gains nothing.

## 2026-11-16: reading an object's deletion protection has its own verb

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Added:** `can_get_protection` on `table` and `namespace`, held by an owner. `GET …/protection` asks it, where it
  asked `can_set_protection`, so the audit trail records a read of the flag under its own relation.
- **Tuples:** none.

## 2026-11-16: publication goes; a tagger tags, and a table's owner sets its contract

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Removed:** `validator`, `validator_effective`, `can_promote` and `can_grant_validator` on `warehouse`, `namespace`
  and `table`.
- **Renamed:** `publisher` and `publisher_effective` to `tagger` and `tagger_effective`. The rung opens `can_create_tag`
  and `can_update_tag`, as before.
- **Added:** `table#can_set_contract`, held by an owner. The contract doors ask it.
- **Tuples:** none is rewritten or removed. A stored `validator` or `publisher` tuple authorizes nothing: a `Check`
  ignores it, and a `Read` of its object still lists it. It goes when its object ends or its principal is offboarded.
- **To do:** grant `tagger` to each pipeline that held `publisher`, or the tag doors refuse it.

## 2026-11-15: `estate#can_declare_unowned_tier` is renamed

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

- **Renamed:** `can_declare_unowned_tier` to `can_declare_unowned_run_rule` on `estate`, held by its `owner` as before.
- **Tuples:** none. The relation is computed, so no tuple is stored under either name.

## 2026-11-13: stored and effective rungs, bounded visibility, a member holds no data rung, one estate verb per door

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

### Stored and effective rungs

On `warehouse`, `namespace`, `table` and `materialized_view`:

- **Changed:** `owner`, `writer`, `reader`, `validator`, `maintainer`, `classifier`, `publisher` and the view's
  `refresher` hold only what was granted on the object itself. Grants are still written to these names and listed from
  them.
- **Added:** an `_effective` twin of each, holding what the bare name used to compute: the rungs that imply it and what
  flows down from the parent. Every `can_*` reads a twin and authorizes what it did, except as below.
- **To look for:** a `Check` or `ListUsers` on a bare rung answers "granted on this object". A client that wants "holds
  it here" asks the twin.

### Visibility

- **Added:** `visible_below` on the same four types: a stored `owner`, `writer` or `reader` (`refresher` on a view) on
  the object or on anything beneath it.
- **Changed:** `can_get_metadata` on `warehouse` and `namespace` reads `reader_effective or visible_below from child`.
  Apart from the project member below, the same subjects see a container as before.

### A project member holds no data rung (behaviour change)

- **Changed:** `warehouse#reader` no longer includes `member from project`. A project's `member` is listed in the tenant
  and sees its roles. Project admins are unaffected.
- **To do:** grant `reader` on the warehouse, at its access door, to each member who should read it.

### One estate verb per door

- **Added** on `estate`, each held by its `owner`: `can_list_all_projects`, `can_finish_project_delete`,
  `can_administer_authz`, `can_declare_unowned_tier`, `can_deregister_unidentified_table`, `can_read_parked_events`,
  `can_replay_parked_events` and `can_administer_estate`.
- **Changed:** `POST /management/v1/projects` asks `can_create_project` (`admin or operator`), where it asked
  `can_observe_events`. An estate `owner` who is not `admin` can no longer create a project, and an `operator` can.
- **Added:** `/management/v1/me` reports `can_create_project` beside `estate_admin`.

### Rolling upgrade

Both releases answer during a rollout, because each pod checks against the model its own image carries and the store
keeps both. Lineage and the console ask verbs that only this model defines, so deploy the catalog's image with or before
theirs.
