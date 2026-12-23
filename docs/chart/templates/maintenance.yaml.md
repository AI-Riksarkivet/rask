# chart/templates/maintenance.yaml

`services.yaml.md` explains the `hasKey` and `required` forms, `args:` and the `schema` init container, which are the same
here.

## `name: {{ include "lance.fullname" . }}-maintenance-worker`

The workers share one queue on the bus, which holds one task for each table (ADR 0198). The worker serves nothing but its
probes and publishes no event itself: it writes each one as a row in the catalog's database, and the catalog sends it
(ADR 0230 §9). A surge pod during a rollout repeats no work, because a task goes to one worker at a time.

## `terminationGracePeriodSeconds: {{ $grace }}`

A stopping worker finishes the pass it is running, for up to `maintenance.queue.drainSeconds`. The render refuses a drain
that does not fit in the grace period, because the pass would be killed halfway.

## `lance.spreadConstraints`

Replicas are spread over the nodes, so that losing one does not stop all maintenance.

## `- { name: MAINTENANCE_CATALOG_URL, value: {{ printf "http://%s-catalog:%v" (include "lance.fullname" $root)...`

Set only while `maintenance.vendWriteCredentials` is on. Maintenance's own identity cannot delete a table's files. For each
table it asks the catalog for a `maintain` credential limited to that table, and the catalog refuses one for a table whose
policy keeps its whole history. With the value off no old version is removed; the checks and reports still run.

A dropped table's bytes are deleted with a credential the catalog issues for that one trash record. Only the catalog ends
the record.

## `- { name: MAINTENANCE_ARRIVAL_ENABLED, value: {{ $arrival | quote }} }`

When on, a commit's announcement schedules its table's pass. It is always rendered, so the worker never uses its own
default. The stream Job declares the consumer `maintenance-arrival` under the same value. The signature settings render
only with it, because only this lane checks a signature.

## `- { name: MAINTENANCE_CATALOG_REQUEST_DEADLINE_S, value: {{ .Values.catalog.requestDeadlineSeconds | quote }} }`

The catalog's own deadline, from the same value. The drift report relies on no request outliving it: it waits this long for
open transactions, and it skips a bucket younger than this, whose warehouse may still be being created.

## `- { name: MAINTENANCE_TRASH_PURGE_ENABLED, value: {{ hasKey .Values.maintenance "trashPurge" | ternary .Val...`

With this on, a drop past its grace period can no longer be undone. The purge runs only after a drift report that finds
nothing, so an estate whose report is never clean reclaims nothing.

## `- { name: MAINTENANCE_TRASH_PURGE_DRY_RUN, value: {{ hasKey .Values.maintenance "trashPurgeDryRun" | ternar...`

Shows what the purge would delete, whether or not the purge is on. With both on, nothing is deleted.

## `- { name: MAINTENANCE_TUPLE_REBUILD_ENABLED, value: {{ hasKey .Values.maintenance "tupleRebuild" | ternary ...`

Asks the catalog to write the missing link between a warehouse and its project in OpenFGA. The catalog takes it from its
own record, and it grants nobody access by itself. A project with no grants is reported and left alone, since its record
names who created it, who may no longer be the one to administer it. The dry run is on by default.

## `- { name: MAINTENANCE_DRIFT_REPAIR_ENABLED, value: {{ hasKey .Values.maintenance "driftRepair" | ternary .V...`

Asks the catalog to revoke the grants of an object that no record names. The catalog judges each one again and refuses if a
record names it, so the report only finds candidates. The dry run is on by default, because a wrong revoke takes a person's
access away.

The same switch has the catalog write back the link between a table or namespace and its container, where OpenFGA lost it.
The link follows from the object's name and grants nobody anything beyond what the container's own grants say.

A dry run can differ from the real run in both directions: the catalog may keep an object it lists, and ending a namespace
also ends the ones beneath it, which it does not list. Every object ended and every namespace read counts against
`maintenance.driftRepairMaxPerTick`, and the next audit takes the rest.

## `- { name: MAINTENANCE_TOMBSTONE_SWEEP_ENABLED, value: {{ hasKey .Values.maintenance "tombstoneSweep" | tern...`

Asks the catalog to end a trash record whose bytes are already gone. The catalog refuses while any object is left. The
limit exists because each record costs a listing of the store.

## `- { name: MAINTENANCE_CONTROL_EMIT_ENABLED, value: "true" }`

Each reclaimed table is announced on the catalog's control topic. The worker signs the event and the catalog verifies the
signature before it publishes.

## `- { name: MAINTENANCE_UNREFERENCED_GRACE_SECONDS, value: {{ required "maintenance.orphanCheck.unreferencedGr...`

A commit that lost leaves a transaction file, and perhaps a deletion file, that Lance's own cleanup never lists. The orphan
check deletes them after this many seconds. Keep it at seven days or more: Lance treats a younger unreferenced file as part
of a write that may still be running (`lance_docs/lance/guide/read_and_write.md`).

## `{{- include "lance.objectStoreSessionEnv" (list $root "MAINTENANCE" "maintenance") | nindent 0 }}`

Maintenance holds no store key (ADR 0170). Its own session can read a table's manifests, refs and transactions, but no
data, and can write and delete nothing, so a compromised pod cannot undo an erasure or a hold.
`lance.objectStorePolicy.maintenance` holds the policy.

## `{{- $extra := list }}`

The buckets that hold tables besides the main one. Tables in a bucket that maintenance does not know are never cleaned. A
warehouse's bucket is read from the catalog's database, so it needs no entry here.

## `- { name: MAINTENANCE_S3_PLATFORM_BUCKETS, value: {{ join "," (compact (concat (splitList "," (include "lance.maintenancePlatformBuckets" .)) (include "lance.storeClients" . | fromJson).buckets)) | quote }} }`

Buckets no warehouse claims: the platform's own, and each client's (`objectStore.provisioning.clients`). One left out is
reported as drift in every audit, and the trash purge then never runs.

## `{{- include "lance.databaseEnv" (list $root "maintenance") | nindent 0 }}`

Maintenance reads the catalog's database as `rask_maintenance` (ADR 0230 §8). A replica runs one task at a time, so its pool
is `postgres.catalog.pool.maintenanceSize` and needs one connection.
