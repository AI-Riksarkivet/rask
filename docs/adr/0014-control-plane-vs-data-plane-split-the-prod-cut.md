# 0014. Control-plane vs data-plane split (the prod cut)

**Status:** accepted, amended by [ADR 0231](0231-the-catalog-keeps-provenance-and-the-lakehouse-runs-no-lineage-service.md) and
[ADR 0207](0207-the-lakehouse-runs-no-dapr-and-each-pod-asks-the-bus-for-a-session.md), which replaced the eventing plane this
record described.

**Decision.** The catalog authorizes the manifest commit and the provisioning operations. Bytes go directly between the
client and the store under scoped, expiring vended credentials, never through the server.

| Plane | Operations | Authorized by |
|---|---|---|
| **Admin / provisioning** | create a project or a warehouse (its bucket and its create-time policy), create or drop a namespace, manage grants | the admin relations on `project`, `warehouse` and `namespace` |
| **Control / coordination** | the manifest-version commit (the single serialization point), rename, declare and deregister, branch and tag, restore, clone, credential vending, DDL | table-scoped relations: the commit call is authorized, not the bytes |
| **Data** | writing fragments, scans and queries, insert, merge, update and delete, blob reads | data-scoped relations; a client writing directly does so under vended credentials that expire |

**Rationale.** This is the cut Lakekeeper and Polaris make, and the authorization model encodes it.
