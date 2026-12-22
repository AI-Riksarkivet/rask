# chart/templates/external-secrets.yaml

## `{{- if not (.Capabilities.APIVersions.Has "external-secrets.io/v1/ExternalSecret") }}`

The External Secrets Operator (ESO) writes every Secret a pod mounts from the secret store. Without it the pods would wait
for Secrets nobody creates, so the render stops. A render without a cluster names the API with `--api-versions`.

## `{{- range $key, $name := include "lance.devCredentials" . | fromJson }}`

The development Postgres and object store keep the credential they were first started with. If its Secret is gone, a
newly generated one would lock every consumer out of the data, so the render stops and points at `docs/OPERATORS.md` § 8.
The check looks for the store's StatefulSet and for its credential's Secret, because on a first install the StatefulSet
exists before any credential does. `lookup` finds nothing without a cluster, so such a render generates.

`database-issuer-password` needs no check: the postgres fixture sets it again each time it is installed.

## `{{- if or (not $held) (dig "metadata" "ownerReferences" list $held) }}`

ESO generates each development credential once, in the cluster. It is a Secret because the development secret store
forgets what it holds when its pod is replaced, and must be given the same values again.

A Secret with no owner was put there by the operator from an existing credential, so nothing is generated beside it. One
that ESO made keeps its ExternalSecret rendered, because removing the owner would delete the Secret.

## `{{- range $consumer, $store := include "lance.databaseStoreRoles" . | fromJson }}`

The database credentials of the catalog and of maintenance, one Secret each, mounted as files. The secret store's
database engine answers each read with a new login role that expires after `postgres.catalog.credentials.ttlSeconds`. ESO
asks for the next one every `refreshSeconds`, and a pool reads the files again at each new connection, so no pod
restarts.

`issued_at` is stamped by the template because the files' own times are when they were mounted. The alert
`DatabaseCredentialNotRenewed` reads it.

ESO logs in to the store as the consumer's own ServiceAccount, to a role that may read that one credential. ESO's own
role can read none. The store revokes a credential when the token that read it expires, so that role's tokens live as
long as the credential.

## `name: {{ include "lance.fullname" . }}-infra-credentials`

OpenFGA's configuration file, with its Postgres password in the datastore address. OpenFGA and its migration mount it at
`/etc/openfga`. It is rendered while the chart runs OpenFGA.

## `{{- if .Values.objectStore.enabled }}`

The development object store's root pair. RustFS signs every temporary session with the root secret, so whoever reads it
can forge a session for anybody. Only the store and the provisioning hook mount it, and only ESO's store policy names its
path. Both halves come from one object, so they cannot be from different pairs.

## `{{- if hasKey (include "lance.natsFiles" . | fromJson) "object-store-bus-creds" }}`

The credential the development object store publishes its write events with. The lakehouse's own pods need no such file,
because they connect to the bus with their ServiceAccount token.
