# chart/templates/catalog-migrate.yaml

## `name: {{ include "lance.fullname" . }}-catalog-migrate-{{ include "rask.bootstrapRev" . }}`

This Job migrates the catalog's database schema (ADR 0230). Each catalog pod waits in an init container for the revision
it needs, so a post-upgrade hook would deadlock `helm --wait`, and a pre-upgrade hook would run before the release has
seeded the secret store the Job logs in to. It is a plain Job instead, applied beside the Deployment ("BOOTSTRAP JOBS" in
`_helpers.tpl.md`).

A Job's spec cannot be changed, so the name carries the revision and every upgrade runs a new one. A run that finds the
schema current does nothing, and two runs at once apply each revision once, behind an advisory lock.

## `{{- include "lance.reconciledJob" "Sync" | nindent 4 }}`

Under Argo CD the Job runs in the same phase as the Deployment that waits for it. It needs no sync wave after the secret
store: its login is retried until the store admits it.

## `backoffLimit: 20`

`lance.bootstrapJobDeadline` is what ends a run that cannot succeed. Early failures are normal on a first install, until
the secret store can log in to the database and issue a credential.

## `serviceAccountName: {{ include "lance.fullname" . }}-sa-catalog-migrate`

The secret store issues the migrator's database credential to this account, and the migrator owns every table. On the
account the other one-shot Jobs share, any of them could be issued it.

## `{{- include "lance.storeIdentity" (list . "database-migrator" "volumes") | nindent 8 }}`

The Job logs in to the secret store with its own token and is issued a credential for this one migration. It holds it in
memory and ends its login when it finishes, which revokes the credential. A run that is killed outright leaves the
credential valid for at most the Job's deadline.

Each connection acts as the migrator's base role, so every table belongs to that role and the store can drop the issued
one.

## `- { name: RASK_DATABASE_CATALOG_ROLE, value: {{ $c.roles.catalog | quote }} }`

Each schema revision grants the catalog and maintenance roles what their code needs, by the names the platform chose in
`postgres.catalog.roles`.

## `- { name: RASK_DATABASE_STATEMENT_TIMEOUT_SECONDS, value: {{ include "lance.bootstrapJobDeadlineSeconds" . | quote }} }`

A revision may run long on a large table, so its statements get the Job's whole deadline. The server then ends the
statement of a run that was killed. Waiting for another session's lock has its own bound, 10 s (`catalog.core.schema`),
and a run that reaches it fails and is retried.

## `args: ["python", "-m", "catalog.schema", "migrate"]`

The catalog's own image runs it, so the revisions are the ones that code was built for. A database already at a revision
the image does not know is refused.
