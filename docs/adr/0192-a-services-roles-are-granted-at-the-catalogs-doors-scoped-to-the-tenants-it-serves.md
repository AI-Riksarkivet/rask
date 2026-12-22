# 0192. A service's roles are grants to its own identity, scoped to the tenants it serves (2026-11-06)

**Status:** accepted, amended by
[ADR 0235](0235-the-rask-operator-declares-projects-warehouses-roles-and-grants-as-kubernetes-resources.md): beside the
catalog's doors, a client may declare a grant as a `LakehouseGrant` in its own repository, which the rask operator writes and
revokes. The estate's own grants are converged by the catalog
([ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)).

## Context

A client's role that comes from the lakehouse's install values makes the lakehouse name its clients. It also gives one grant two
writers, so an upgrade or a boot erases what a door granted.

A decision role held only on the estate root cannot be scoped: its holder may ask what any principal may do on any object of the
estate. The namespace spec defines a request's identity and `PermissionDenied`, and no grant or decision surface, so
authorization is the implementation's.

## Decision

1. **A service's roles are grants to its own identity.** No value of the product chart grants a client one.
2. **The decision scope is a relation on a project and a warehouse.** `decider` there is held by a named account alone, and
   `can_decide_access` is inherited by what the project or the warehouse holds. A project's `security_admin` has it too. The
   estate root keeps `decider` for a service serving every tenant.
3. **The decision door answers inside its caller's scope.** It decides only the objects in scope. One outside it is answered
   refused, exactly as one that does not exist, and the audit names what fell outside.
4. **A machine role names one account.** A grant door asks the model before the store, so a `decider` is never granted to a
   role's assignees.
5. **A converger touches only what git declares.** The catalog revokes a machine role on the estate root only where it names one
   of the release's own accounts and the release does not declare it. A grant to any other principal stands.

## Consequences

- A client's grant outlives every upgrade and boot. It ends where it was made, or when its principal is offboarded.
- A release that drops a component offboards the component's principal, since an account the release no longer renders is no
  longer one of its own.
- An install from git grants no client anything.

## Considered options

- **Refuse the whole call 403 when one asked object lies outside the scope:** a client reads a 403 as "this service may not ask"
  and fails every gate closed, so one foreign or dropped table in a batch would take a scoped client down. A 403 beside a
  refusal would also tell a scoped service which names exist in another tenant.
- **An empty chart value for clients to fill:** a grant has one writer, and the lakehouse names no client.
- **Recognise the release's own accounts by their name prefix:** a client's ServiceAccount can carry the release's prefix.
- **Scope the member expansion and event feed roles too:** the feed is the whole estate's by nature, so both stay estate roles.
