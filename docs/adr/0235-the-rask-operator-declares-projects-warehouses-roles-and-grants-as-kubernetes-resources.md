# 0235. The rask operator declares projects, warehouses, roles and grants as Kubernetes resources (2026-12-07)

**Status:** accepted, built in `operator/`. Supersedes the tenant part of
[ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)
(tenants declared in the chart's values and converged by the catalog); its tenant shape and its naming rule stand.

## Context

Tenants declared in the chart's values have no status per object, make every tenant a change to the lakehouse's own values, and
cannot declare a grant on a namespace or to a person.

## Decision

1. **Four namespaced resources in the API group `rask.dev`**, version `v1alpha1`: `LakehouseProject`, `LakehouseWarehouse`,
   `LakehouseRole` (a project's role and its members) and `LakehouseGrant`. The group names the product and no organisation. A Go
   operator in `operator/` reconciles them, shipped as its own image and Helm release, with its resource definitions in a chart of
   their own. A later stable version is served beside `v1alpha1` with a conversion.
2. **Only through the catalog's API.** The operator calls the catalog's own doors with its pod's projected token, and holds no Secret
   access and no store, bus or OpenFGA credential. The catalog stays the record; deleting the operator loses nothing.
3. **The estate's own grants stay the catalog's.** The chart keeps an `estate` section (the first admin, the release's own service
   roles, and the operator's role), which the catalog converges. The operator cannot grant itself authority.
4. **The operator's authority is one narrow role on the estate root**: it creates and changes projects, warehouses and roles, and
   grants on them and on namespaces. It holds no data rung and is vended no credential.
5. **A resource refers only to resources in its own Kubernetes namespace, and each watched namespace declares only the ids it is
   listed for.** The operator is one identity at the catalog for every namespace it watches, so being watched is a position, and
   zero trust admits nothing by position.
   - The operator chart's `watchNamespaces` maps a namespace to the project and warehouse ids its resources may declare, each an exact
     id or a prefix ending in `*`. The release's own namespace may declare any id unless it is listed.
   - A resource naming an id outside its namespace's list, or an id another resource holds, reports `Conflict`, and no catalog door is
     called for it.
   - A role or a grant is confined through the project or warehouse it references, and the list is read again at each reconcile.
   - A resource whose id left its namespace's list changes nothing more, and releases the object when it is deleted.
6. **An object that already exists is adopted only on request** (`adopt: true`). Otherwise the resource reports `Conflict` and changes
   nothing.
7. **A declared object is `managed_by: git`**, and its doors refuse a change to what git declares of it.
8. **Grants reach projects, warehouses and namespaces, to machines and to people.** A grant on a namespace that does not exist reports
   `Waiting` and applies when it does. Deleting a grant resource revokes the grant it wrote and no other. Tables are not declared.
9. **Deleting a project or warehouse resource keeps the object and its data** (`deletionPolicy: Retain`, the default) and releases it
   to its doors. `Delete` is an explicit choice per resource and calls the catalog's delete without `force`, so it never removes a
   protected or non-empty object.
10. **Drift is corrected on a timer and reported first**: each resource carries `Ready` and `Drifted` conditions, the difference found,
    and the generation it acted on. `CatalogAnswered` says whether the catalog answered when it was last asked, and `Ready` keeps
    what it answered before, so an outage of the catalog stops nothing that waits for a resource. A failed reconcile is tried again
    after a wait that never exceeds the timer's.
11. **The operator is optional and ships no tenant.** Without it the lakehouse serves its API as before, and the catalog starts empty.
12. **A warehouse declares its managed access and a project its maintenance policy**, through the catalog's own doors, which then
    admit the declaring identity alone. A field left out means off, and no policy of the project's own. The policy is set before the
    project is `Ready`, so no table is made ungoverned.
13. **A resource that is not well is seen from outside the cluster's API**: the operator exports a gauge of its resources by kind and
    readiness, the lakehouse's alert rules hold one on it, and `deploy/argocd/lakehouse-health.yaml` is the health check the platform
    loads into Argo CD.
14. **The operator holds no right across the cluster**, so a namespace deleted before its tenant resources takes the operator's Role
    with it and waits for an administrator. `docs/OPERATORS.md` § 2 holds the order that avoids it and the way out.

## Consequences

- Go is a third product plane, with its own gates in `make check` and the Dagger lanes.
- A mistaken delete or an Argo CD prune never removes a warehouse of tables.

## Considered options

Read from an operator that installs a catalog server, a Terraform provider and two operators for other catalogs:

- **A stored admin secret, or a first caller who takes the server over:** the operator presents a short-lived pod token and a role
  declared in git.
- **Ownership recorded only on the declaring side:** a change made by hand would stand until the next reconcile. rask's doors refuse
  it.
- **Deleting data when a declaration is removed:** a mistaken delete would take the tables with it.
