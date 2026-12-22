# 0206. The tenant stays above the warehouse, names belong to the warehouse, and the catalog converges the estate's grants (2026-11-13)

**Status:** accepted, amended by
[ADR 0235](0235-the-rask-operator-declares-projects-warehouses-roles-and-grants-as-kubernetes-resources.md): projects,
warehouses, roles and tenant grants are declared as resources the rask operator reconciles. The catalog converges the estate's own
grants alone.

## Context

Lance decides nothing above a namespace. A directory catalog has one root and a table's location is relative to it
(`lance_docs/ns_catalog/catalog/dir/index.md`), and Lance's own docs map another catalog to the first namespace segment
(`lance_docs/ns_catalog/namespace/index.md`). So the levels above, and who owns a name, are rask's to decide.

Where a top-level name is global to the install, a caller asking for one another warehouse holds is refused and learns that it
exists.

Projects, warehouses and grants that exist only because a door was called are lost to an install from git.

## Decision

1. **The project stays above the warehouse.** The project is the people-and-policy scope (admins, members, roles, labels), and
   the warehouse is the storage-and-naming scope.
2. **A warehouse is the first segment of every identifier** (`acme$bronze$t`). The catalog routes a request by that segment to the
   warehouse's root, where its own directory catalog lives. A name is unique per warehouse.
3. **The catalog converges the estate's own grants from what the chart declares**: the estate's administrators and the roles the
   release's services hold on its root. It does so on a tick, through the writes its doors make, so each is audited and authored
   by the declaration.
4. **Which extra data buckets a warehouse's tables may spread into is an estate-wide list** until tenants need it per warehouse.

## Consequences

- Converging adds no workload and no identity, since the catalog is already the authorization store's only client.
- One grant's failure is counted and leaves the others to the tick. A tick on an estate as declared changes nothing.

## Considered options

- **Fold the project and the warehouse into one tenant object:** Lakekeeper, Polaris, Gravitino and Unity Catalog all put the
  tenant one level above the object that holds storage.
- **A bootstrap Job that writes the grants:** a second writer beside the catalog, with a credential of its own and no record of
  what a run changed.
