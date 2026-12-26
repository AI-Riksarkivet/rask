# chart/templates/services.yaml

Several values here use `hasKey` with `ternary` instead of `| default`. Sprig's `default` replaces an explicit `false` or
`0`, and a bare reference renders `""` for a key that `helm upgrade --reuse-values` left out, which the service refuses at
boot. A value under `required` stops such an upgrade at the render.

## `{{- range $component := include "lance.catalogComponents" . | fromJsonArray }}`

One template renders both Deployments of the catalog's image, `<release>-catalog` and `<release>-catalog-rows`, each with a
Service (ADR 0239). The second answers the doors that read or rewrite rows, so a request that fills its memory ends no pod
that checks permissions or commits. They differ in their limits, replicas, pool size, service name and the two settings
below. A value set under `resources`, `autoscaling` or the pool for one of them rolls only that one.

## `- { name: LANCE_BACKGROUND_WORK, value: "false" }`

The rows pods run no timer, backfill or control lane: the catalog's own pods do.

## `- { name: LANCE_ROWS_ADDRESS, value: "{{ include "lance.fullname" . }}-catalog-rows.{{ .Release.Namespace }}.svc:{{ .Values.s...`

Where the catalog passes on a request that reads or rewrites rows. A process without it answers those doors itself, so the
rows pods must not get it: they would pass each request on to one another.

## `{{- $_ := include "lance.databaseConnections" $root }}`

Renders nothing. It stops the render when every holder's pool together needs more connections than the Postgres server
allows.

## `args:`

Do not set `command:`. It would replace the image's ENTRYPOINT, which is tini, and make uvicorn PID 1. The kernel drops a
signal PID 1 raises on itself, so uvicorn's closing SIGTERM is lost and a running request holds the pod past its grace
period. It also drops a SIGKILL sent from inside the pod.

`rask.shutdownArg` sizes uvicorn's graceful shutdown from the pod's termination grace, and `rask.headerLimitArgs` sets the
largest request header it reads.

`rask.proxyHeaderArgs` makes uvicorn trust the Gateway's `X-Forwarded-For`. Without it every request carries the Gateway's
address in the logs and the audit records.

## `args: ["python", "-m", "catalog.schema", "wait"]`

The pod waits until `catalog-migrate.yaml` has brought the database to its image's schema, while the old pods keep serving.
It fails at once on a schema whose floor is above the image or on a missing privilege, and after
`postgres.catalog.schemaWaitSeconds` otherwise. The catalog checks again before it serves.

## `{{- if not .Values.autoscaling.enabled }}`

Under an autoscaler the Deployment renders no `replicas`, because Argo CD would set the rendered count back each time the
autoscaler changed it. Turning autoscaling on in a running release drops the Deployment to one replica until the
autoscaler's first sync.

## `{{- include "lance.databaseEnv" (list $root "catalog") | nindent 12 }}`

The catalog's database (ADR 0230) and its pool. `lance.databasePool` sizes it for each of the two Deployments.
A connection must be replaced within the life of the credential it opened with, which `recycleSeconds` bounds. The
credential is a mounted file, read again at each new connection.

## `- { name: LANCE_PUBLIC_PATH_PREFIX, value: {{ include "rask.catalogPublicPrefix" . | quote }} }`

The route forwards the path unchanged and the catalog strips this prefix from it. The route takes the prefix from the same
helper.

## `- { name: LANCE_MAX_CONCURRENT_WRITES, value: {{ $writes | quote }} }`

Each admitted write holds a request thread. The render refuses a limit that, with the four threads that may wait for a commit
turn, would reach `services.catalog.requestThreads`, because reads would then wait behind writes.

## `- { name: LANCE_MAX_CONCURRENT_WRITE_BYTES, value: {{ include "lance.maxConcurrentWriteBytes" . | quote }} }`

The memory of the writes admitted at once is bounded by what they count for, their bodies as sent and then their rows
unpacked, so many small ones may run beside each other and few large ones.

## `- { name: LANCE_TRASH_GRACE_DAYS, value: {{ hasKey .Values.catalog "trashGraceDays" | ternary .Values.catal...`

0 turns recovery off, and a drop deletes at once. A fraction of a day is valid, so do not add `| int`: it would turn 0.04
into 0.

## `- { name: LANCE_RESERVED_BUCKETS, value: {{ join "," (compact (concat (splitList "," (include "lance.platformBuckets" .)) (include "lance.storeClients" . | fromJson).buckets)) | quote }} }`

Buckets no warehouse may claim: the platform's own and each client's on the development store. The catalog reserves its own
root bucket itself.

## `- { name: LANCE_MULTIBASE_DATA_BASES, value: {{ .Values.catalog.multibase.dataBases | default (list) | join...`

The locations a create may spread its fragments over with `?data_base=`. Empty turns this off.

## `{{- include "lance.objectStoreSessionEnv" (list $root "LANCE" "catalog") | nindent 12 }}`

The catalog holds no store key (ADR 0170). It exchanges its ServiceAccount token at the store's STS for each session,
its own and every one it vends. The STS endpoint is always named, because boto3 would otherwise send the token to AWS's
public one. The chart has no value for a separate STS endpoint, which a deployment on AWS needs.

## `{{- include "lance.secretStoreEnv" (list $root .Values.services.catalog.appId) | nindent 12 }}`

The catalog logs in to the secret store under its own role and reads its signing key and its commit-id key there
(ADR 0169). Do not pass a secret in the environment.

## `- { name: LANCE_VENDING_MODE, value: {{ .Values.vending.mode | quote }} }`

`web_identity` gives a client a short session limited to one table's files. With `mode_b` no credential leaves the catalog
and clients read and write through it.

## `{{- with .Values.vending.encryption }}`

Rendered only when set. The client's object store library drops an option it does not know without an error, so an empty
value would leave a writer sending plaintext under a config that says otherwise.

## `- { name: LANCE_CONTROL_EMIT_ENABLED, value: {{ hasKey .Values.catalog "controlEmit" | ternary .Values.cata...`

Publishes changes to grants, tags, projects and the like on `catalog.control.v1`. Every replica follows that topic and
answers `GET /management/v1/events` from what it has seen.

## `- { name: LANCE_EVENTS_RELAY_PERIOD_SECONDS, value: {{ required "catalog.eventsRelay.periodSeconds is unset: ...`

An event is first a row in the catalog's database, and this timer publishes the ones a door did not (ADR 0230 §7). Keep the
period well under the stream's two-minute duplicate window, so that an event sent twice is stored once. It renders whatever
`controlEmit` says, because a door's lineage markers use the same rows.

Each timer in this file runs once a period on one replica, however many there are. None can be turned off.

## `{{- with include "lance.doorEnv" (list $root true (list "catalog" "maintenance")) }}{{ . | nindent 12 }}{{- end }}`

The commit feed serves only announcements whose signature it can verify, so it needs the signers' names whether or not
`controlEmit` is on. `RASK_CONTROL_SIGNER_ROLES` renders without auth too: the relay of owed events verifies in every mode, and
refuses for good an event whose signer it was not told of.

## `- { name: LANCE_FGA_MAINTAINERS, value: {{ include "lance.fgaMaintainers" $root | quote }} }`

The identity that may rewrite how a table is stored. `can_maintain` and `can_write_data` do not imply each other, so never
add a writer here. With `maintenance.vendWriteCredentials` off the list is empty and nothing is granted.

## `- { name: LANCE_OWN_ACCOUNTS, value: {{ include "lance.ownAccounts" $root | quote }} }`

The catalog takes back each grant the declaration wrote and no longer names, whoever holds it. From the accounts listed
here it also takes every estate role the declaration does not name, whoever granted it, so a role granted at an access door
to an account outside the release stands.
