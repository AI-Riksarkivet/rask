# 0015. #3-A — per-warehouse bucket (physical multi-tenancy)

**Status:** accepted, amended by [ADR 0206](0206-the-tenant-stays-above-the-warehouse-names-belong-to-the-warehouse-and-the-catalog-converges-what-git-declares.md)
(a request reaches its warehouse by the first segment of the name, with no binding and no default root to fall back to).

**Decision.** A warehouse is one physically separate bucket, provisioned and governed through the catalog's management
API, never a prefix of a shared bucket. Creating a warehouse provisions the bucket, records it as the warehouse's root,
writes the authorization edges (the warehouse's project as its parent, the caller as its owner) and sets the create-time
policy its tables carry (`data_storage_version=2.2`, stable row ids).

**Rationale.** A Lance dataset is self-contained under one root, because its references are relative, so a bucket per
warehouse needs no change to any manifest. A fresh bucket is also the one boundary at which the two create-time-only
table properties can be enforced for everything inside it.
