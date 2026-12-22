# 0016. #3-B — Lance multi-base (throughput, tiering, DR)

**Status:** accepted, amended by [ADR 0175](0175-a-data-base-is-its-tables-storage.md)
(a data base is reached under the catalog's own identity, with no credential of its own).

**Decision.** The catalog exposes Lance's `data_bases`, so one table can span several buckets through `base_paths[]` and
`base_id`: writes go round-robin over the bases, reads fan out. A base must be on the allowlist
`LANCE_MULTIBASE_DATA_BASES`; any other is refused 400, so a caller cannot point a table at an arbitrary bucket to read
from it or write to it.

**Rationale.** Lance keeps a table portable while it spans locations, because its paths stay relative to each base.
Iceberg stores absolute paths, and Delta loses portability on a shallow clone.

Multi-base is for throughput, tiering and disaster recovery. Isolation between tenants is the warehouse's bucket
([ADR 0015](0015-3-a-per-warehouse-bucket-physical-multi-tenancy.md)), a separate axis.
