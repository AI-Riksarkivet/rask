# 0235. The rask operator declares projects, warehouses, roles and grants as Kubernetes resources (2026-12-07)

**Status:** accepted, not yet built (XC-233, #889). Source: the owner, 2026-12-07, through the multi-question tool
("Entities operator"; "Before the first release"; "A resource in git") and the `/grill-with-docs` session on #889 of the
same day. Supersedes the tenant part of
[ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)
(the chart's `catalog.declared` projects, warehouses and grants, and the catalog's converge of them); its tenant shape
and its naming rule stand. Builds the operator ADR 0206 left "planned" (XC-210, #817).

## Context

The catalog converges the tenants the chart's values declare (ADR 0206). That gives no status per object, makes every
tenant a change to the lakehouse's own values, and cannot declare a grant on a namespace or to a person. The owner's
rule (2026-12-07): GitOps wherever it costs neither cloud native nor zero trust.

Read from source on 2026-12-07, for each decision below:

- `lakekeeper/lakekeeper-operator` (`27fa1e1`): one resource that installs a server; project, warehouse, namespace,
  user and role resources are listed as planned. Its bootstrap call carries no credential.
- `lakekeeper/terraform-provider-lakekeeper` (`f93f551`): where Lakekeeper declares projects, warehouses, namespaces,
  users, roles and their assignments, signing in with an OAuth client secret. A create fails on an object that exists
  until it is imported; a destroy deletes without `force`; drift is corrected at the next apply.
- `antoniocali/polaris-k8s` (`7ce2d0d`) and `crflynn/polaris-kubernetes-operator` (`6b7826a`): Go on kubebuilder, 12
  and 14 resources reconciled through Polaris's APIs with an admin client secret read from a Secret. The first adopts
  an existing object silently, always deletes, and reconciles only on a changed spec; the second has an explicit
  `ownershipMode` and `deletionPolicy`, same-namespace references, a configured watch scope and a 30-second recheck.

## Decision

1. **Four namespaced resources, `v1alpha1`, in the API group `rask.dev`** (`apiVersion: rask.dev/v1alpha1`: the group
   names the product, never an organisation that runs it), reconciled by a Go operator on kubebuilder that lives in this repository
   under `operator/` and ships as its own image and Helm release, its resource definitions in a chart of their own
   (ADR 0153): `LakehouseProject`, `LakehouseWarehouse`, `LakehouseRole` (a project's role and its members) and
   `LakehouseGrant`. A later stable version is served beside `v1alpha1` with a conversion.
2. **Only through the catalog's API.** The operator calls the catalog's own doors with its pod's projected token and
   holds no Secret access, no store, bus or OpenFGA credential. The catalog stays the record; deleting the operator
   loses nothing.
3. **The estate's own grants stay the catalog's.** The chart keeps an `estate` section (the first admin, the release's
   own service roles, and the operator's role), which the catalog converges as today. The operator cannot grant itself
   authority, and no hook holds an OpenFGA token. Every other part of `catalog.declared`, and the catalog's converge of
   it, is removed in the same change.
4. **The operator's authority is one narrow role on the estate root:** it creates and changes projects, warehouses and
   roles and grants on them and on namespaces. It holds no data rung and is vended no credential.
5. **A resource refers only to resources in its own Kubernetes namespace,** and the operator watches a configured list
   of namespaces (its own by default). A second resource declaring an id another holds reports `Conflict`.
6. **An object that already exists is adopted only on request** (`adopt: true`); otherwise the resource reports
   `Conflict` and changes nothing.
7. **A declared object is `managed_by: git`,** and its doors refuse a change to what git declares of it, as today.
8. **Grants reach projects, warehouses and namespaces, to machines and to people.** A grant on a namespace that does
   not exist reports `Waiting` and applies when it does. Deleting a grant resource revokes the grant it wrote and no
   other. Tables are not declared.
9. **Deleting a project or warehouse resource keeps the object and its data** (`deletionPolicy: Retain`, the default)
   and releases it to its doors. `Delete` is an explicit choice per resource, calls the catalog's delete without
   `force`, and so never removes a protected or non-empty object.
10. **Drift is corrected on a timer** and reported first: each resource carries `Ready` and `Drifted` conditions, the
    difference found, and the generation it acted on.
11. **The operator is optional and ships no tenant.** Without it the lakehouse serves its API as before. A first
    install's projects and warehouses are resource files in git; the development estate and the end-to-end lane declare
    theirs under `deploy/`, and the catalog starts empty.

## Why this differs from the references

- **No admin secret.** All four references start from a stored admin credential or a first-caller-wins bootstrap. rask's
  operator presents a short-lived pod token and a role declared in git (zero trust).
- **A lock on the server.** The references record ownership only on their own side (Terraform state, a resource's
  status), so a change by hand stands until the next reconcile. rask's doors refuse it.
- **Data kept by default.** Three of the four delete when a declaration is removed. A mistaken delete or an Argo CD
  prune must never remove a warehouse of tables.

## Consequences

- `CONTEXT.md` changes with the code: **Declaration** becomes the lakehouse resources a cluster holds from git, and the
  chart's remaining part is the **estate declaration**.
- The development estate's tenants become resource files carrying `adopt: true`.
- Go becomes a third product plane, with its own gates in `make check` and the Dagger lanes.
- `docs/architecture/operator-findings.md` is corrected with the Terraform provider and the two Polaris operators it
  did not read.

## Amendment (2026-12-11): each watched namespace declares only the ids it is listed for

Source: the owner, 2026-12-11, on the final review of the operator (#889, finding 2). §5 and §6 left a gap: the operator
is one identity at the catalog for every namespace it watches, so any watched namespace could declare, or adopt with
`adopt: true`, any project or warehouse no live resource held, another team's included. Being watched is a position,
and zero trust admits nothing by position.

- The operator chart's `watchNamespaces` maps each namespace to what its resources may declare:
  `<namespace>: {projects: [...], warehouses: [...]}`, every entry an exact id or a prefix ending in `*` (no other
  pattern). A namespace mapped to `false` is not watched, and one mapped to anything but lists is refused at render.
  The release's own namespace may declare any id unless it is listed with lists of its own.
- A project or warehouse resource naming an id outside its namespace's list reports `Ready=False` reason `Conflict`
  (the `Conflict` condition's reason `NotAllowed`, its message naming the id), on create and adopt alike, before any
  catalog call and before the operator's finalizer is added. It never holds the id against a resource inside the list.
- A role or grant is confined through what it references: it waits until the project or warehouse resource it names in
  its own namespace is Ready and inside that namespace's list, which is read again at each reconcile, not trusted from
  the referent's last status. A grant's revoke at deletion goes only to an object its spec still resolves to, or to one a
  project or warehouse resource of its own namespace declares.
- A resource that held an id before its namespace's list was narrowed changes nothing more; once deleted it releases the
  object (never deletes it), unless a resource inside the list declares the same id.
