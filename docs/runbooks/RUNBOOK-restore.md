# Backup & restore runbook

How the estate is backed up, and the **order-sensitive** procedure that restores it to one consistent point. rask runs no
backup of its stores: the catalog's database and OpenFGA's are on the platform's Postgres, and the tables and the
control root on the platform's object store, and each is the platform's to back up (ADR 0228). rask's part is this
procedure, the restore point the platform's backups must make together, and the proof of one form of it:
`make backup-restore` (`dagger call backup-restore`, `.dagger/backup_restore.go`) backs up an estate made through the
catalog's doors with the development form of this runbook's steps (`scripts/estate_backup.sh`, against the development
fixtures only), writes more, replaces the Postgres server and the object store with empty ones, restores, and fails on
any record that is not as it was backed up.

**What is proved, and what is not.** The lane proves the logical form: `pg_dump` of each database and a copy of every
bucket, both taken at one point inside the read-only window, restored into a freshly provisioned server and an empty
store. It does not prove a point-in-time restore of the Postgres server (§ Restore from a point-in-time restore of the
server), nor a store snapshot (the chart's `backups.volumeSnapshot`, a bucket's versioning or replication): both are
written here from what they restore, and neither has been drilled.

## What holds the estate's state

| Store | What | Whose backup |
|---|---|---|
| **the catalog's database** (`postgres.catalog.database`, schema `rask`) | the governance records (ADR 0230: principals, roles, projects, warehouses and their bucket claims, each table's and namespace's row with its location, protection and trash, data directories, base records, labels, contracts, maintenance policies, erasure obligations, the declared grants, events owed) and provenance (ADR 0231) | the platform's Postgres |
| **OpenFGA's database** (`postgres.database`) | every tuple: who may do what on each object, and the store's record of the tuple migrations it ran (`tuple_migration:<id>` on the estate root) | the platform's Postgres |
| **the object store** | every table's bytes, versions, tags and branches (Lance's own layout), each root's `__manifest` (the names of its tables and namespaces), and the control root's records about each commit (`lakehouse.records.control_prefixes`: each commit's author record, the reconcile's marks and pending entries); every bucket the estate uses: the control bucket (`objectStore.bucket`), each data base (`catalog.multibase.dataBases`) and each warehouse's bucket | the platform's object store |
| **each bucket's tags, and any object's** | the warehouse that holds the bucket (`rask.warehouse`, written by the catalog when it made the bucket) and a client's bucket mark (`rask.client`, written by the provisioning hook). rask tags no object and grants no identity `s3:PutObjectTagging`; a tag the platform put on an object is kept all the same | with the bucket |

**Not backed up, by design:** the bus (NATS JetStream streams are a log of what was announced, not a record the estate
reads its state from: provenance is rows of the catalog's database); the secret store (the platform's own backup; the
dev OpenBao holds nothing its seed cannot write again); GreptimeDB's telemetry. A bucket's event configuration is the
store's own (the fixture's `rask-rustfs-bucket-events` CronJob puts it on every bucket), and the store's identities and
policies are git's (the provisioning hook converges them in development, the platform's IAM in production).

## The restore point: one point, inside the read-only window, for all four

**The rule: both databases and every bucket are taken at one point inside the read-only window, after every credential
vended before the window has expired.** Inside the window nothing changes any of the four (below), so every instant of
it is the same state: a `pg_dump` and a bucket copy taken minutes apart inside it are one point, and so are a
point-in-time restore target and a store snapshot that both fall inside it. Any other pair is not a restore point.

1. **The read-only window stands the four still.** With `readOnlyWindow: true` every write door answers 503 with
   `Retry-After`, the catalog's timers hold (the owed-steps timer, the commit reconcile) and maintenance's worker holds
   (`catalog.api.maintenance_mode`).
2. **Credentials vended before the window expire first.** A writer's session vended before the window may still put a
   data file or a staged manifest, never a final manifest (the vend's `NeverAFinalManifest` deny, `catalog.core.vending`),
   so no commit lands; but a maintain-tier session may delete objects (`_MAINTAIN_ACTIONS` grants `s3:DeleteObject`)
   until it expires. So the point is taken `vending.ttlSeconds` (900 s by default) after the last pod from before the
   window stopped (or the store's shortest session, if longer), and a restore is closed no sooner (§ Back up step 2).
3. **Both databases from that point.** They share one server (ADR 0230 §8). A logical dump takes one snapshot per
   database, so two dumps are one point only inside the window; the server's point-in-time restore takes both from one
   snapshot, at a target time inside it.
4. **The store from that same point.** Copying a table's root is enough for Lance to read it where it lands
   (`lance_docs/lance/format/table/layout.md` § Dataset Portability), as long as every base its manifests name comes from
   the same point too: buckets keep their names, so every bucket the estate uses is restored from that point.

**A store taken at another time is a degraded restore, never a restore point.**

- *A store older than the databases* holds rows whose bytes are gone: a table row whose location is empty
  (`absent_datasets`), a version the provenance names and no manifest holds, an erasure obligation over bytes that do
  not exist. Refuse it.
- *A store newer than the databases* is not healed either, and nothing pages for most of what it leaves. The commit
  reconcile keeps its place in each table's version log on the store (`_commit_marks/`, read by
  `commit_records.read_marks`) and forgets a commit's author record once it is announced (`_commit_authors/`); about 20
  minutes after a commit (the reconcile's 600 s period and its 600 s grace) the store holds a mark past it. A store
  copied after that is restored with marks past commits the restored databases never recorded: those versions are never
  announced again, their provenance door answers 404 for good, and erasure and the downstream walk never see them. Bytes
  a cleanup, purge or erasure removed after the databases' point are gone while the restored rows still name them. A
  version committed after the databases' point but before the reconcile passed it is announced when the reconcile
  reaches it, from its author record. The lane's red check restored the buckets from after two commits and the
  databases from before them, and the first door read after the restore failed:
  `GET .../table/upgrade-lane$curated$daily/provenance -> 404: ... "no commit of version 3 of upgrade-lane$curated$daily is recorded"`.

## Back up

The production steps are the platform's: its Postgres and its object store, reached with its own tooling and
identities. `scripts/estate_backup.sh` is the development and lane form of the same steps (§ In development and the
lane); it refuses any cluster whose Postgres and store are not the development fixtures.

1. **Open the window** (git): `readOnlyWindow: true`, and let the release roll (an Argo CD sync).
2. **Wait out the credentials** (the operator): once neither the catalog's Deployment nor the maintenance worker's runs a
   pod of an earlier template (`kubectl rollout status`, then no pod of another `pod-template-hash`), wait the longer of
   `vending.ttlSeconds` and the store's shortest session (900 s on AWS STS and RustFS). A pod from before the window
   vends until it is gone, so the wait starts when the last one is, never at a new pod's start.
3. **Both databases** (the platform's DBA): `pg_dump --host <postgres.externalHost> --username <the DBA> --dbname
   <postgres.database> --format custom --file openfga.dump`, then the same for `postgres.catalog.database` into
   `catalog.dump`. One database at a time, never `pg_dumpall`: it carries the logins the secret store issued and the
   DBA's own role. The dumps hold the estate's records and belong wherever the platform keeps its secrets' backups. A
   point-in-time restore target inside the window, after the wait, is the same point (§ Restore from a point-in-time
   restore of the server).
4. **Every bucket** (the platform's store administrator, with the store's own tooling: its replication, its copy tool, or
   an S3 client signed as its administrator, since no rask identity may read every bucket): every bucket the estate uses
   with its tags and every object's tags, and a listing of every object's key, size and SHA-256, which is the
   restore's acceptance. A store snapshot inside the window, after the wait, is the same point.
5. **Close the window** (git): `readOnlyWindow: false`.

## Restore

In order. Each step names whose it is.

1. **Open the window** (git): `readOnlyWindow: true`, rolled out. Nothing writes from here on. Wait out the credentials
   as in § Back up step 2, unless the store is a new one, which refuses every session it did not issue.
2. **The Postgres server** (the platform's DBA): a server with the roles and both databases provisioned as the
   platform provisions them, never from a dump. For OpenFGA's database (`postgres.database`), the database and the role
   OpenFGA connects as (`postgres.user`), which owns its objects. For the catalog's, the base roles, the issuer and the
   ender, the database owned by the migrator, and the server-wide grants (`CONNECT`, `pg_signal_backend` for the
   ender): ADR 0230 §8, of which `deploy/fixtures/postgres/chart/files/provision.sql` is the development form. A dump
   of one database names the roles that own and are granted its objects, so each must exist first: a missing one fails
   the restore, naming it. Then each database from its dump, OpenFGA's first: `pg_restore --host
   <postgres.externalHost> --username <the DBA> --dbname <database> --clean --if-exists --single-transaction
   --exit-on-error <database>.dump`. A restore onto a new server has a new address: set `postgres.externalHost` in git,
   which the release gives OpenFGA, the catalog, maintenance and the secret store's database engine alike.
3. **The object store** (the platform's store administrator, its own tooling): every bucket from the same point. A
   bucket is written only when it is empty, or emptied first, so nothing written after the point survives, an object
   rewritten since with the same size included. Each bucket's tags are put as backed up, and removed where the backup
   held none; each object is put with its tags. **The acceptance:** every bucket is read back and compared with the
   backup's listing by key, size and SHA-256, and its objects' tags with the backup's; the window is not closed until
   every bucket compares equal. A bucket the store holds and the backup does not was made after the restore point; it is
   left for the audit, which names it (`orphan_buckets`).
4. **Database credentials** (the operator, `kubectl`): each consumer's login was issued by the secret store's database
   engine on the server the restore replaced, so every ExternalSecret whose generator issues one is made to sync at once
   (`kubectl annotate externalsecret <name> force-sync=<now> --overwrite`) and waited for until its
   `status.syncedResourceVersion` changes and it is Ready. The engine's revocation of an old lease drops a role that is
   no longer there (`DROP ROLE IF EXISTS`), which ends nothing.
5. **The store's event configuration** (the platform's): every bucket the restore made is given the store's event
   configuration again before the window closes, so maintenance hears of what lands in it.
6. **Close the window** (git): `readOnlyWindow: false`. The release rolls every catalog and maintenance pod, so each
   starts on the restored stores: it reads the new credential, exchanges its token for a new store session (a session
   the replaced store issued is unknown to the new one), and boots with no row cached from before the restore. The
   migration Job finds the schema at its revision and applies nothing; the catalog's boot converges the estate
   declaration's tuples, and runs no OpenFGA tuple migration the restored store records as run.

### In development and the lane: `scripts/estate_backup.sh`

The same steps against the development fixtures (`deploy/fixtures/postgres`, `deploy/fixtures/rustfs`), and only
there: the script refuses a cluster without the postgres fixture's StatefulSet, the rustfs fixture's StatefulSet and
its root pair's Secret `<release>-object-store-root`, because its reach into them (a shell in the server's pod as its
superuser, the store's root pair) is the fixtures' alone. With KUBECONFIG naming the cluster and STORE_ENDPOINT the
store's S3 endpoint:

```bash
scripts/estate_backup.sh backup /scratch/backups/<UTC>    # § Back up steps 2 to 4
scripts/estate_backup.sh restore /scratch/backups/<UTC>   # § Restore steps 2 (the dumps) to 5
```

Every subcommand refuses to run outside the window: each Deployment's spec sets the read-only flag, the controller
observed that spec, every replica is of it, and no pod of an older template runs (readiness is not asked: after a lost
store the pods are unready, which is where a restore starts). Each that copies or restores then waits out the
credentials, counted from the window's completed rollout plus the pods' termination grace, and checks the window
again; there is no flag that skips either. A backup refuses a directory that already holds anything, and holds each
bucket's copy to the store's own listing of it (key and size), so an object the copy skipped fails the backup rather
than going missing from the copy and its acceptance alike. Every AWS setting of the caller's environment (keys, profile,
endpoint, config and credentials files) is cleared before it starts, so nothing of the operator's own can send a copy
or a restore anywhere but the fixture's store, and the store's root pair is held in a file of the run's own and removed
when it ends. A bucket is restored over only with `RESTORE_REPLACE=1`. The store's event configuration is the fixture's
CronJob, run once. Each step is also a subcommand of its own (`backup-databases`, `backup-store`,
`restore-databases`, `restore-store`, `credentials`, `store-events`); the providing of the server, its roles and the
store, and the opening and closing of the window, are the fixtures' install and git's.

### Restore from a point-in-time restore of the server

Not drilled. A point-in-time restore brings back the whole server as it was at the target time, `pg_authid` with it:
every role, server-wide, with its password verifier and `VALID UNTIL`. So it is never layered on a freshly provisioned
server; it replaces the server.

1. **Open the window** (git), as above.
2. **The server** (the platform): restore it to a target time inside the window of the backup, after that window's
   credential wait. Both databases come back from that one instant, and the roles with them: the base roles, the
   issuer, the ender, and every login the secret store's engine had issued and not yet dropped at the target time.
   - **Those logins are live again** until their `VALID UNTIL` (at most `postgres.catalog.credentials.ttlSeconds`, 3600 s by
     default), including any the engine revoked after the target time: drop them before the window closes. They are
     the `LOGIN` members of the catalog's base roles that are not the issuer:
     `SELECT r.rolname FROM pg_roles r JOIN pg_auth_members m ON m.member = r.oid JOIN pg_roles b ON b.oid = m.roleid WHERE r.rolcanlogin AND b.rolname IN ('rask_migrator', 'rask_catalog', 'rask_maintenance')`,
     each dropped as the issuer drops one (`DROP ROLE IF EXISTS`, the ender ending its sessions).
   - **The issuer's password** is the one it had at the target time. rask never rotates it; if the platform rotated it
     since, set the engine's connection password again (the platform's, in the secret store).
   - **OpenFGA's role** comes back as it was, and so does its password: if the platform changed it since, its
     connection Secret is the platform's to set again.
3. **The object store**, **database credentials**, **the store's event configuration** and **close the window**: steps
   3 to 6 above, the store from the same point inside the window.

## What a restore leaves

- **The bus keeps what it announced after the point.** A commit the restore discarded was announced on the commit topic,
  and its version number goes to the next commit to that table and ref after the restore. That commit is announced
  under an id of its own: a commit's run id, and the envelope id it makes, are derived from its transaction's uuid as
  well as its version (`catalog.core.commit_ids`), so a follower that acts on each id once, and the bus inside its
  duplicate window, take it as the new commit it is. A follower that keeps state per version sees a version announced
  twice and re-reads the table at it ([COMMIT-EVENTS.md](../COMMIT-EVENTS.md) § A restore). An event owed at the point
  is sent again. Two bounded cases announce one commit under two ids, both outside a restore
  ([COMMIT-EVENTS.md](../COMMIT-EVENTS.md) § Run ids across releases): a commit announced by a release before the
  transaction uuid joined the id and found again by the reconcile after the upgrade, and a commit whose door could not
  read its transaction back (`transaction_unread` at WARNING in the catalog's log). A follower's cursor ahead of the
  restored feed does not stall (§ The cursor rule).
- **Every restored object's modification time is the restore's.** A file the restore wrote reads as younger than the
  manifests that reference it; maintenance's listing-floor pass is what makes such residue reclaimable again
  (`maintenance.services.floor`). Every restored manifest reads as committed at the restore, while each provenance row
  keeps the time it was recorded: the commit reconcile looks each version it finds young up by its key, so a commit the
  catalog recorded is never announced again, however long before the restore it was recorded
  (`catalog.services.commit_reconcile.RecordedCommits.among`).
- **Credentials vended before the window** have expired before the point is taken and before a restore is closed (§ The
  restore point), and a replaced store refuses every session it did not issue.

## Proved by the lane

`make backup-restore` runs the logical form of this procedure, in its development form (§ In development and the
lane), on an empty k3s with authentication on, waiting out the default `vending.ttlSeconds` (900 s, the shortest session
RustFS issues) from the window's completed rollout and the pods' termination grace, before the backup and before the
restore. The
platform's tooling in § Back up and § Restore is the same order and the same acceptance, not the same commands, and is
not drilled. The upgrade lane's estate (three versions and a tag, a derived table whose
commits name their run and input, two tables in the trash, a role and its assignee, a direct grant, a label, a contract)
is made through the doors and recorded; the window is opened, the estate backed up by `scripts/estate_backup.sh backup`,
and in the same window a bucket of its own is backed up, an object of it rewritten with the same size and its tag
dropped, and a restore into it must be refused until `RESTORE_REPLACE=1`, then read the object and its tag back as
backed up; the window is closed; rows are inserted, a run-naming commit made, carol granted, a trashed table undropped,
a kept one dropped and a table created; the window is opened again and the Postgres and store fixtures are uninstalled with their volumes and
installed empty; `scripts/estate_backup.sh restore` runs and the window is closed. Then the estate must read exactly as
recorded (every table's versions, tags and rows, every access answer, every holder of every action, the role's
assignees, the label, the contract, each version's provenance, the upstream link, the trash, the listings), the table
made after the backup must be unknown, every tuple the estate declaration asks for held, and the restored estate must
take writes (rows, a grant, a run-naming commit, an undrop), each read back; the commit feed must announce the insert
the restore discarded and the restored catalog's insert at the same version under two ids; maintenance's audit after
the restore may report nothing its audit before the backup did not, and no catalog or maintenance pod started on the
restored stores may log an ERROR.

The live suite's authorization matrix (`tests/e2e-py/test_the_catalog_is_correct.py`) does not run in the lane: it needs
`scripts/e2e_live.sh`'s estate (a project with its warehouse, the console's service account token, OpenFGA's own token
and store), which the lane's release is not. What a restore could change of its answers is the tuples and the catalog's
records, and the lane reads both whole: every access answer and every holder of every action on the estate, and every
tuple the declaration asks for.

## Restore the control root's records alone

The control root's records (each commit's author and mark, the identity of each file a commit added, and maintenance's
copy of them: `lakehouse.records.control_prefixes.RECORD_PREFIXES`) are objects of the control bucket, so the estate's
restore above brings them back with it. A record can also be lost alone, by a bad write or a delete, while every table
stays intact; for that the control-root backup copies the records, at their own granularity, and restores them (the
chart's CronJob `backups.controlRoot`).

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
- Read maintenance's next audit (`reconcile_clean` or `reconcile_drift` in its log): a finding it did not report before
  the restore names what the restore point left (§ The restore point).
- See [RUNBOOK-oncall.md](RUNBOOK-oncall.md) for the failure modes you may hit during recovery.
