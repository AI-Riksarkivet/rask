# 0098. A namespace Overwrite replaces only an empty namespace, and a Skip drop finishes the trailer (LH-037, 2026-10-05)

**Status:** accepted, amended by [ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)
(a namespace belongs to the warehouse its name starts with, so there is no binding to keep or remove).

**Overwrite.** `CreateNamespaceRequest.mode` Overwrite ("the existing namespace is dropped and a new empty namespace with
this name is created", `lance_docs/ns_catalog/spec.yaml`) drops an empty namespace and creates it afresh. It needs what a
drop needs, `can_delete` and no deletion protection, beside the right to create. The old namespace's grants, protection
and maintenance policy go with it, and the caller owns the new one.

A namespace that holds a table or a child namespace is refused 409 (code 3), naming what it holds. A create door offers no
cascade: destroying a subtree is asked for on the drop door with `behavior=Cascade`.

**Skip.** `DropNamespaceRequest.mode` Skip over an absent namespace still removes the protection, the policy and the grants
a drop would have removed, and then answers success. A retry after a drop that died half-way therefore leaves nothing a
reused name inherits. It does not do so while the namespace is in the trash, whose grants an undrop needs. What lay
beneath an absent namespace cannot be listed, so grants there are not reached.

Skip answers 200 with a body. The spec's prose for the mode says 204 while its operation declares only 200, and pylance's
client cannot parse an empty 204.
