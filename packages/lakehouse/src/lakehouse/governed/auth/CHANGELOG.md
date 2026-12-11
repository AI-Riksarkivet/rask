# Authorization model changelog

One entry per change to `model.fga` that a store holding tuples has to know about, newest first.

`MODIFIES_TUPLES` says whether tuples already in a store are rewritten or removed by the change. `ADDS_TUPLES` says
whether the change writes new tuples into a store. When both are `FALSE`, deploying the model is the whole migration:
`write_model.py` writes it, and every tuple in the store keeps its name and is read by the new model as it stands.

## 2026-12-11: a `creator` rung, register above create, and the warehouse's policy verbs

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

Row LH-633 (#904).

- **Added:** `warehouse#creator` and `namespace#creator`, each a stored rung with its `creator_effective` twin
  (`creator or writer_effective`, and `or creator_effective from parent` on a namespace), granted at the access doors
  through the new `can_grant_creator` (`manage_grants or (creator_effective and pass_grants)`). A creator creates
  tables and namespaces in its container and beneath, and sees those containers: `creator` joins `visible_below` and
  `creator_effective` joins the container's `can_get_metadata`. No data rung reads it, so a creator reads, writes and
  sees no table it did not make; the catalog makes it the owner of what it makes, as for every create.
- **Changed:** `can_create_table` and `can_create_namespace` on `warehouse` and `namespace` read `creator_effective`
  (they read `writer_effective`, which `creator_effective` holds, so every writer keeps creating).
- **Added:** `can_register_table` (`modifier_effective`) on `warehouse` and `namespace`. `RegisterTable` asks it on the
  parent in place of `can_create_table`, so a writer or a creator no longer registers existing storage.
- **Added:** `warehouse#can_skip_recovery_window` and `warehouse#can_override_descendant_protection`, each
  `owner_effective`, and on `namespace` (both) and `table` (the first) each `... from parent`. A drop with `purge=true`
  where the warehouse keeps a recovery window asks the first on the object dropped; a cascade with `force=true` that
  meets a protected descendant asks the second on the namespace dropped. A modifier holds neither, and a table's own
  owner does not hold the first unless it owns the warehouse.
- **Added:** `estate#can_adopt_bucket` (`owner`): a warehouse create that takes over a bucket standing with no
  warehouse's mark asks it on the estate root. The declaring identity does not hold it: it never sends `adopt_bucket`.
- **Tuples:** none written or removed. A writer who registered tables is granted `modifier` on the namespace to go on
  doing so; a caller who purged inside a recovery window or forced a cascade over protection as a modifier is granted
  ownership of the warehouse, or no longer does.

## 2026-12-07: `operator` is the declaring identity's role, and it declares projects

```text
MODIFIES_TUPLES: TRUE
ADDS_TUPLES:     FALSE
```

Row XC-234 (#890), ADR 0235.

- **Changed:** `estate#operator` is `[user]` alone (it was `[user, role#assignee] or admin`): one account granted by
  name, reached from no tier, so the estate's `admin` no longer holds it and a role's assignees cannot.
- **Changed:** `estate#can_create_project` is `admin` (it was `admin or operator`). The plain create door is the estate
  administrator's; the declaring identity makes a project only as git's.
- **Added:** `estate#can_declare_projects`, `can_declare_warehouses`, `can_declare_roles` and `can_declare_grants`, each
  computed from `operator`. No tuple names one. `can_declare_projects` is asked by the project doors: a create with
  `managed_by: git`, and a project's read, protection, delete and release while git declares it.
- **Tuples:** an `operator` tuple whose user is `role:<id>#assignee` is no longer valid under the model and is deleted
  at the raw tuple door before the upgrade; the declaration converge does not revoke a tuple it holds no row for. An
  `operator` tuple naming a `user:` stands and now carries the declaring verbs, so one written for the plain create door
  is reviewed and removed unless that account is the rask operator's. The chart declares the role for the operator's
  ServiceAccount (`operator.enabled`, `lance.fgaEstateRoles`).

## 2026-12-03: the decision door's governance probe is removed

```text
MODIFIES_TUPLES: TRUE
ADDS_TUPLES:     FALSE
```

Row LH-630 (#881).

- **Removed:** `estate#governance_prober` and `estate#can_probe_governance`, which opened the decision door's
  `governed` and `locate` routes. Both routes are deleted: their one caller was the lineage service, which the lakehouse
  no longer runs, and the published targeting contract offers a notifier `check` and `list-users` only.
- **Changed, comments only:** `can_read_parked_events` and `can_replay_parked_events` name the catalog's events-owed
  doors, the doors that ask them.
- **Tuples:** the release's former lineage ServiceAccount, `<release>-sa-lineage`, held `decider` and
  `governance_prober` on the estate root from the catalog's declaration. The declaration converge revokes them on its
  first tick under the new release only where `rask.declared_grants` holds a row for them: a tuple the converge wrote and
  recorded. It does not revoke a tuple it holds no row for (one written before that ledger existed, or one the store
  already held when the declaration asked for it), and its sweep of the release's own accounts no longer reaches the
  departed account, which is not among them. Such a tuple stays, estate-wide, for a ServiceAccount name anyone allowed to
  create one in the release's namespace could create again. The upgrade step in `docs/OPERATORS.md` § 2 ("Upgrading to a
  release that runs no lineage service") lists them and revokes `decider` at the raw-tuple door. A `governance_prober`
  tuple cannot be revoked at any door: the raw-tuple door refuses a relation the model does not define (400), and the
  current model reads no such relation, so the tuple confers nothing.

## 2026-11-23: a describer sees without reading, and a modifier runs the lifecycle without granting

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

Row LH-570 (#790).

- **Added:** two assignable rungs, each a stored relation and its `_effective` twin, on `warehouse`, `namespace` and
  `table`: `modifier` and `describer`. The ladder is owner > modifier > writer > reader > describer. Both are also
  assignable on `project`, where one grant covers every warehouse of the project. Their grant actions,
  `can_grant_modifier` and `can_grant_describer`, follow the other rungs' on a warehouse, a namespace and a table
  (`manage_grants`, or the rung held together with `pass_grants`); on a project they are the project `admin`'s.
- **Added:** `table#can_review_access` and `namespace#can_review_access`, each `owner_effective or manage_grants`: the
  verb the doors that list, probe and graph access ask. They asked `can_drop` and `can_delete`, which a modifier now
  holds. Every owner still passes, inside a managed scope too; a modifier does not.
- **Changed, seeing:** `can_get_metadata` reads `describer_effective` (it read `reader_effective`), and
  `visible_below` counts a stored `modifier` or `describer`. Every reader, writer and owner still holds it, since each
  rung holds the ones below. `can_be_notified` stays the reader's. A materialized view is seen by a describer of its
  namespace.
- **Changed, lifecycle:** on a table `can_drop`, `can_set_protection`, `can_get_protection`, `can_label`,
  `can_set_contract`, `can_deregister`, `can_create_branch`, `can_restore`, and beside a tagger `can_create_tag` and
  `can_update_tag`, read `modifier_effective` (they read `owner_effective`); on a namespace `can_delete`,
  `can_set_protection`, `can_get_protection` and `can_label` do. `maintainer_effective` holds a modifier where it held
  an owner, and `writer_effective` holds a modifier. Every owner still holds each, through the ladder.
- **Unchanged:** `manage_grants`, `pass_grants`, `can_revoke_grant`, `can_read_assignments`, `can_move` (grant
  authority and the drop's rung together) and `can_classify`. A modifier hands out nothing and does not see who holds
  what; `classifier` and `tagger` do not include seeing the object.
- **A store's tuples:** none is rewritten or added. An existing grant keeps its meaning and gains nothing.

## 2026-11-16: reading an object's deletion protection has its own verb

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

Row LH-585 (#813).

- **Added:** `table#can_get_protection` and `namespace#can_get_protection`, each `owner_effective`: the verb `GET
  …/protection` asks. It was asked on `can_set_protection`, so the audit trail, which records the relation, read an
  owner's look at the flag as an arming. Computed, so every owner holds it and no tuple is written.

## 2026-11-16: publication goes; a tagger tags, and a table's owner sets its contract

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

Row LH-594 (#832), ADR 0212.

- **Removed:** `validator`, `validator_effective`, `can_promote` and `can_grant_validator` on `warehouse`,
  `namespace` and `table`. The catalog has no promotion to approve.
- **Renamed:** `publisher` and `publisher_effective` are `tagger` and `tagger_effective`. The rung still opens
  `can_create_tag` and `can_update_tag` and nothing else: a pipeline marks the version it vetted with a tag.
- **Added:** `table#can_set_contract: owner_effective`, the verb the contract doors ask. Computed, so every owner
  holds it and no tuple is written.

**Stored `validator` and `publisher` tuples.** No door rewrites or removes them. The model no longer defines either
relation, so a stored tuple under one authorizes nothing: measured 2026-11-16 on the pinned OpenFGA, a `Check` ignores
it, a `Read` of its object still lists it, and a delete of it under the new model answers 200. Each therefore ends as
every tuple of its object does, when the object ends or its principal is offboarded. A deployment whose pipeline
identity held `publisher` grants it `tagger` (a declared grant, `catalog.declared.grants`), or it is refused the tag
doors.

## 2026-11-13: stored and effective rungs, bounded visibility, a member holds no data rung, one estate verb per door

```text
MODIFIES_TUPLES: FALSE
ADDS_TUPLES:     FALSE
```

Rows LH-222 (#144) and LH-076 (#128).

### Stored and effective rungs

`warehouse`, `namespace`, `table`, `materialized_view`:

- `owner`, `writer`, `reader`, `validator`, `maintainer`, `classifier`, `publisher` and the view's `refresher` now
  hold only what was granted on the object itself: each is its directly assignable types and nothing more. Every
  tuple in a store is already exactly that, which is why none is rewritten. Grants are written to and listed from
  these names, as before.
- Each has an `_effective` twin (`reader_effective`, …) carrying what the bare relation used to compute: the rungs
  that imply it and what flows down from the parent. No `can_*` reads a bare data rung: each that meant one reads
  its twin, so what an action authorizes is unchanged, with the one exception below.
- A `Check` or `ListUsers` on a bare rung now answers "granted on this object", where it answered "holds it here".
  The previous answer is the twin. The catalog names a bare rung only when it writes or reads a grant: the grant
  door's own-access guard asks the twin of the rung being granted, and the erasure door reads a table's owners from
  `owner_effective`.

### Visibility

- New `visible_below` on the same four types: a stored `owner`, `writer` or `reader` (`refresher` on a view) on
  this object or on anything beneath it. It recurses downward through `child` and never reads a twin.
- `warehouse#can_get_metadata` and `namespace#can_get_metadata` read `reader_effective or visible_below from
  child`, where they read `reader or can_get_metadata from child`. Who sees a container is unchanged: a subject
  granted on one deep table still sees the path to it. The cost of a refusal changes: each descendant is visited
  once and contributes its own tuples, where each used to resolve its inherited rungs back up to the project.

### A project member holds no data rung (behaviour change)

- `warehouse#reader` no longer includes `member from project`. A project `member` is listed in the tenant, sees its
  roles (`can_list_roles`) and is what a notifier re-checks; they read, see and are notified about a warehouse only
  once granted `reader` (or more) on it or beneath it.
- No tuple is written to keep the old access: a member who should read a warehouse is granted `reader` on it at the
  warehouse's access door by whoever manages its grants. Project admins are unaffected (`admin from project`).

### One estate verb per door

`estate`:

- New computed relations, each `owner`: `can_list_all_projects`, `can_finish_project_delete`,
  `can_administer_authz`, `can_declare_unowned_tier`, `can_deregister_unidentified_table`,
  `can_read_parked_events`, `can_replay_parked_events`, `can_administer_estate`. No tuple names one.
- `/management/v1/me` reports `can_create_project` beside `estate_admin`, so the console offers "New project" to
  exactly the callers the door admits.
- `can_observe_events` is asked by `GET /management/v1/events` alone. `POST /management/v1/projects` asks
  `can_create_project` (`admin or operator`, ADR 0143), so an estate `owner` who is not `admin` no longer creates a
  project, and an `operator` does.

### Rolling upgrade

A pod of the previous release checks against the model its own image carries, which the store keeps, so both
releases answer during a rollout. Lineage's park doors and the console ask verbs only this model defines, so the
catalog's image is deployed with or before theirs.
