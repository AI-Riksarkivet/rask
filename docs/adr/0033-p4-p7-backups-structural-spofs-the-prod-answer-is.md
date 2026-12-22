# 0033. P4/P7 — backups + structural SPOFs: the prod answer is externalize, not in-chart HA

**Status:** accepted, amended by [ADR 0153](0153-the-app-chart-is-the-product.md) and
[ADR 0228](0228-the-chart-runs-no-postgres.md) (the chart runs neither the object store nor a Postgres, so the
single-replica copies and the backup jobs this record weighed are gone).

**Decision.** The object store and the databases are not made highly available inside the chart. Production names the
platform's, which carry their own replication and backup.

**Rationale.** High availability in the chart would mean shipping an object-store operator and a database operator, and
running them, to protect copies production does not use.

**What is still owed:** no RPO or RTO is documented. What must be restored together, and how, is in
[DURABILITY.md](../DURABILITY.md) and [RUNBOOK-restore.md](../runbooks/RUNBOOK-restore.md).
