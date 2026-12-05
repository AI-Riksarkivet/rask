# Backup & restore runbook

How the estate is backed up, and the **order-sensitive** procedure to restore it. rask runs no database: the catalog's
database (its principals, and each record kind ADR 0230 moves there) and OpenFGA's datastore are on the platform's
Postgres, which the platform backs up and restores (in development, the `postgres` fixture, which has no backup); the
control-root backup copies none of them. Provenance is rows of the catalog's database (ADR 0231), so it comes back with
that database, and the commit feed is the bus's `LINEAGE` stream, which no backup here holds. The object-store `VolumeSnapshot` leg is
not drilled: validate it on your cluster's CSI driver before trusting it in an incident.

> The in-cluster backups are the SELF-CONTAINED path. With a managed S3 (object store), use ITS PITR + snapshots
> instead and set `backups.volumeSnapshot.enabled=false`. This runbook is for the in-cluster path.

## What is backed up (and what is NOT)

| Artifact | What | Where | Template |
|---|---|---|---|
| **VolumeSnapshot** | the RustFS fixture's data PVC = the **Lance lakehouse** (every tier + registry data) | cluster CSI VolumeSnapshot | `backup-snapshot.yaml` (`backups.volumeSnapshot`) |
| **control-root records** | the governance records still on the object store, the prefixes `lakehouse.records.control_prefixes.RECORD_PREFIXES` names: `_file_identities/`, `_policies/` (maintenance's own state), `_maintenance_due/`, `_maintenance_files/`, `_commit_authors/`, `_commit_marks/`, `_erasure_obligations/`, `_erasure_releases/` | a timestamped prefix, `_backups/control/<UTC>/` by default | `scripts/control_root_backup.py` |
| **the catalog's database** | principals, roles, each table's and namespace's deletion protection, its trash and a table's location (`rask.governed_objects`), the data directories a table registered (`rask.data_directories`), each table's base record (`rask.base_records`, `rask.base_entries`), the branches a recoverable delete hid (`rask.hidden_branches`), the clone endings whose tags are still owed a release (`rask.clone_endings`), each project's label definitions and the labels its objects carry (`rask.label_definitions`, `rask.labels`), data contracts, maintenance policies, projects, warehouses (each holding its bucket's claim) and the tuples the catalog wrote from git's declaration, and the provenance of every announced commit (`rask.provenance`,
`rask.provenance_links`, `rask.provenance_declared`, `rask.provenance_tables`, ADR 0231): the rows of schema `rask` (ADR 0230) | the platform's Postgres backup | the platform's |

> **The VolumeSnapshot row needs a cluster that can take one.** Measured 2026-09-14 on the k3s dev
> cluster: `kubectl get volumesnapshotclass` answers *"the server doesn't have a resource type"*, and
> `backups.volumeSnapshot` is off in the live release — so on this cluster the registry data in that row
> is covered by **nothing**. That is why the control-root row exists: it needs no CSI, and it restores
> RECORDS rather than a whole store, which is the right granularity for "somebody deleted the trash
> records".

**Not backed up** (accept the loss window or externalize — see [docs/adr/0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md "P4/P7"](../adr/0033-p4-p7-backups-structural-spofs-the-prod-answer-is.md) and
[DURABILITY.md](../DURABILITY.md)): GreptimeDB local WAL/metadata (metrics — reconstructable; the secret store
is the platform's and backs itself up), and OpenFGA's database, which is the platform's to back up. The
development `postgres` fixture has no backup.

## Consistency: restore OpenFGA's database and the object store as a pair

OpenFGA's tuples name the tables and namespaces the object store holds. Restoring one far from the other leaves
grants on objects that do not exist. **Restore OpenFGA's database (through the platform's Postgres restore) and the
object-store snapshot from the SAME backup window.** A follower's cursor ahead of a restored feed does not stall: the
feed answers a cursor beyond its head with its newest seq, and the follower re-reads it from its oldest row
([COMMIT-EVENTS.md](../COMMIT-EVENTS.md) § The cursor rule).

## Restore — the object store (the Lance lakehouse)

1. Provision a new PVC from the VolumeSnapshot (`dataSource: {kind: VolumeSnapshot, name: <snap>}`).
2. Point the RustFS fixture's StatefulSet at it (or restore into the existing PVC per your CSI driver's clone flow).
3. Restart the store; then `catalog`/`maintenance` reconnect (their `/readyz` gates hold them out until the
   object store answers).

## Restore — the control root (the records still on the object store)

The control root holds the estate's governance as small JSON objects. The Lance data can survive intact
while every statement about **who may touch it** is gone, and that is a different failure from losing a
dataset — so it has its own backup and its own restore.

Every run signs with a session a ServiceAccount token is exchanged for (`RASK_S3_*`: `RASK_S3_ENDPOINT_URL` and `RASK_S3_STS_ENDPOINT` at the
store, `RASK_S3_ASSUME_ROLE_ARN` at the identity's role and `RASK_S3_WEB_IDENTITY_TOKEN_FILE` at a token from
`kubectl create token <ServiceAccount> --audience <objectStore.identity.audience>`):
`backup` and `verify` with the control-root backup's (`<release>-sa-backup-control-root`, whose policy reads the records
and writes only the backups), and `restore`, which writes records, with the catalog's (`<release>-sa-catalog`), the one
identity whose policy writes them.

```bash
# Back up. --dest ANOTHER BUCKET for real DR; the default lands under the control root itself.
uv run python scripts/control_root_backup.py backup --root s3://lance-catalog

# Is the backup intact? (ask this BEFORE an incident)
uv run python scripts/control_root_backup.py verify --from s3://lance-catalog/_backups/control/<UTC>

# Rehearse into a scratch prefix — the DEFAULT, because it risks nothing.
uv run python scripts/control_root_backup.py restore \
    --from s3://lance-catalog/_backups/control/<UTC> --into s3://lance-catalog/_restore_probe

# Replace the live records. Refused without --force, deliberately.
uv run python scripts/control_root_backup.py restore \
    --from s3://lance-catalog/_backups/control/<UTC> --into s3://lance-catalog --force
```

**EXERCISED 2026-09-14 against the live estate**, which is the only reason this section is here rather
than in a plan: 1,454 records backed up, `verify` intact with 0 missing and 0 changed, and a restore into
a scratch prefix returning `verified: true` with 0 mismatched.

Two things that exercise taught, each of which had already produced a wrong answer once:

- **A backup of a live root is not a point-in-time snapshot.** Three `_tasks/` records changed between
  the listing and the copy on a single run. The manifest records the ETag of what was COPIED, so `verify`
  answers "is this backup intact", and the records that moved are reported separately as `raced`.
- **Clear a failed restore's residue before retrying.** A store that keeps objects as files can be
  left by a partial run with a zero-byte object named `<prefix>` that blocks the correct run from creating
  `<prefix>/...`: `head_object` finds the child and `list_objects_v2` does not (measured on MinIO; unmeasured on
  RustFS, which also lays objects out on a filesystem). Delete every key under the target prefix first, and the
  `<prefix>` key itself (boto3 `list_objects_v2` then `delete_objects`), and confirm with the same API the tool uses.

## After restore

- Watch `/readyz` on the catalog flip to 200.
- Drive one read (`GET /api/catalog/management/v1/commit-events?limit=1`, and `GET /api/catalog/management/v1/table/<name>/downstream` for a table you
  know has derived tables) to confirm provenance resolves against the restored data.
- See [RUNBOOK-oncall.md](RUNBOOK-oncall.md) for the failure modes you may hit during recovery.
