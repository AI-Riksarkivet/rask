# chart/templates/catalog-migrate.yaml

Rationale for `chart/templates/catalog-migrate.yaml`. It lives here because Helm stores the chart's templates in
every release revision, under a 1 MiB ceiling. Each section is headed by the template line it explains.

## `name: {{ include "lance.fullname" . }}-catalog-migrate-{{ include "rask.bootstrapRev" . }}`

THE RELEASE MIGRATES THE CATALOG'S DATABASE SCHEMA (ADR 0230 §11). A bootstrap Job, not a Helm hook ("BOOTSTRAP JOBS"
in `_helpers.tpl.md`): the catalog's pods wait for the schema, so a post-upgrade hook would deadlock `--wait
--wait-for-jobs`, and a pre-upgrade one would run before the release has seeded the store it logs in to. Applied in the
same wave as the Deployment, `--wait-for-jobs` waits for it beside the pods, each new catalog pod's init step waits for
the revision it applies (`services.yaml`, `python -m catalog.schema wait`), and the release succeeds once both are done.
Named by the release revision, so every upgrade runs it again (a plain Job's spec is immutable) and a run that finds the
schema at the image's head applies nothing. Two runs at once (an Argo CD sync beside a Helm upgrade) apply each revision
once: `catalog.core.schema.migrate` applies every pending revision in one transaction behind a transaction-scoped
advisory lock.

## `{{- include "lance.reconciledJob" "Sync" | nindent 4 }}`

Under Argo CD the Job is a `Sync` hook (`lance.reconciledJob`): every sync re-runs it, a reaped Job is no drift, and the
migration runs in the same phase as the Deployment it orders through the init step. No sync wave holds it after the
store it logs in to: the same release seeds its role there, its login asks again until the store admits it, and a run
the store issues no credential fails and is retried, as under Helm.

## `backoffLimit: 20`

A failed run is retried, and `lance.bootstrapJobDeadline` bounds them all: the store issues the migration no credential
while its engine cannot log in to the server as the issuer (in development, until the postgres fixture's provisioning
Job has created the issuer once the release has seeded its password), and the migrator waits up to its connect wait
(600 s by default) for a server that refuses its connection, so the deadline, not the retry count, ends a run that will
never succeed.

## `serviceAccountName: {{ include "lance.fullname" . }}-sa-catalog-migrate`

THE MIGRATION'S OWN IDENTITY ([[LH-614]]), tokenless on the account (`security-sa.yaml`): the migration calls no
Kubernetes API, and the one token its pod holds is projected for the store's audience (`lance.storeIdentity`). It is an
account of its own rather than the one-shot Jobs' `sa-jobs` because the store issues the migrator's database credential
to it: the Job logs in to the store role `<release>-database-migrator`, bound to this account alone, whose policy reads
`<mount>/creds/<release>-migrator`, lets the token look itself up and end itself, and grants nothing else. A Job sharing
`sa-jobs` would have been able to have the migrator's credential issued to it.

## `{{- include "lance.storeIdentity" (list . "database-migrator" "volumes") | nindent 8 }}`

THE MIGRATOR'S CREDENTIAL IS ISSUED FOR ONE MIGRATION (ADR 0230 §8, amended 2026-11-29): the Job logs in to the store
as its own account with the token projected here (and the store's CA, when the platform's store names one), is issued a
credential by the store's database engine (`RASK_DATABASE_CREDENTIALS_MOUNT`, `RASK_DATABASE_ENGINE_ROLE`,
`lance.databaseEnv`), holds it in memory, and ends its own login when the migration ends, which ends the credential's
lease: no migrator credential stands between two releases, and no Secret, env value or argument holds one. A run
stopped by SIGTERM (the deadline, an eviction, a drain) ends its login as a failed run does (`catalog.schema`); only one
killed outright leaves its credential to live out its lease, at most the Job's deadline (`lance.bootstrapJobDeadlineSeconds`)
after its issue, which is also its store token's life. The end is asked again while the store refuses it, since a store
applies a release's identities after the release's Job may have run (`SecretStore.revoke_own_login`). Each connection acts as the migrator's base
role (`RASK_DATABASE_ROLE`), so every object the migration makes belongs to `postgres.catalog.roles.migrator` and the
issued role owns nothing when the engine drops it. The migrator owns the database and every object of schema `rask`, so
only this Job is issued its credential; the catalog's pods hold the catalog's.

## `- { name: RASK_DATABASE_CATALOG_ROLE, value: {{ $c.roles.catalog | quote }} }`

Each revision grants the catalog and maintenance roles exactly what their code reads and writes, by the names the
platform gave them (`postgres.catalog.roles`), so the grants are reviewed in git with the table they are on.

## `- { name: RASK_DATABASE_STATEMENT_TIMEOUT_SECONDS, value: {{ include "lance.bootstrapJobDeadlineSeconds" . | quote }} }`

The migration's statements are bounded by the Job's deadline, not by the pools' `postgres.catalog.pool.statementTimeoutSeconds`:
a revision's change may run long on a large table, and the deadline ends the run anyway, so the server ends a statement of
a run the deadline killed rather than leave it running. A change's wait for another session's lock is bounded on its own
(`RASK_DATABASE_LOCK_TIMEOUT_SECONDS`, 10 s by default), and a run that hits it fails on one line for the Job to run again.

## `args: ["python", "-m", "catalog.schema", "migrate"]`

The catalog's own image runs the migration, so the revisions applied are the ones the image's code was built for. `args`,
never `command`: the image's ENTRYPOINT is its tini. It exits 0 naming the revision the database holds and 1 with the
reason it refused on one line, among them a database already at a revision this image does not know, which a newer
release migrated, and a statement the database refuses (a grant to a role it does not know), in the database's own words.
