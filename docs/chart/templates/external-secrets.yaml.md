# chart/templates/external-secrets.yaml

Rationale for `chart/templates/external-secrets.yaml`. It lives here because Helm stores the chart's templates in
every release revision, under a 1 MiB ceiling. Each section is headed by the template line it explains.

## `{{- if not (.Capabilities.APIVersions.Has "external-secrets.io/v1/ExternalSecret") }}`

THE EXTERNAL SECRETS OPERATOR IS A PREREQUISITE ([[XC-004]]; owner, 2026-10-05: platform-run, rask never
installs it). Every Kubernetes Secret a pod mounts is written here from the store, and no credential
is a chart value, so with no operator nothing would deliver one: the render refuses rather than installing
a release whose pods wait on Secrets nobody creates. `.Capabilities` is the cluster's own answer on an
install or upgrade; a cluster-less render states the target with `--api-versions`.

## `{{- range $key, $name := include "lance.devCredentials" . | fromJson }}`

AN ESTATE THAT ALREADY HOLDS DATA KEEPS ITS CREDENTIALS. The development Postgres and the object store keep the
password and root they were initialised with, so generating fresh ones beside them hands every consumer a
credential its server refuses. Each credential is guarded on its own (`$unlocks`), and a store counts only once it
was given a credential, because each fixture is installed before rask and its StatefulSet exists on a fresh install:
`postgres-password` while the development Postgres's StatefulSet (`lance.postgresFixtureHost`) and its password's
Secret, `<host>-auth`, both exist (`$postgres`); `object-store-secret-key` while the object store's StatefulSet and its
root's Secret, `<release>-object-store-root`, both exist (`$objectStore`). On an upgrade of an estate whose store exists,
that credential's Secret must already exist: carried forward from the current credential before the first upgrade, and
rotated in place afterwards (docs/OPERATORS.md 8). A credential no store holds (one added later) is
generated when absent. `lookup` answers only against a cluster, so a cluster-less render and a fresh install, where no
store exists yet, generate.

The catalog database's issuer password (`database-issuer-password`) takes no such guard: no store is initialised with
it. The postgres fixture's provisioning Job sets the issuer's password from the store on every run (`ALTER ROLE ...
PASSWORD`, its `files/provision.sql`) and the dev store's seed rewrites its database engine's connection with it, so a
regenerated one is applied at the next install of the fixture, which `make k3s-up` runs before rask's release.

## `{{- if or (not $held) (dig "metadata" "ownerReferences" list $held) }}`

THE DEV OPENBAO'S CREDENTIALS, GENERATED IN THE CLUSTER. The render carries none: ESO's Password generator fills
each credential's own Secret (`lance.devCredentials`) once (`CreatedOnce`) and never again, and the dev OpenBao's seed
mounts them as one directory and writes each key into the in-memory store. It is a Secret rather than store-only because the store
forgets: the development Postgres and the object store keep what they were initialised with across an OpenBao
replacement, so the next seed must write the same values. `keep` holds it through an uninstall for the same
reason the data volumes are held. Rendered only for the chart's own dev store (`lance.mintsDevCredentials`);
a real deployment is refused before it gets here (prod-credentials.yaml), and a platform store holds
credentials its operator provisioned. Rotation: docs/OPERATORS.md.
A Secret that exists with no owner was carried forward by the operator from the credentials the stores already
hold, so nothing here generates beside it; one ESO created (owned by this ExternalSecret) keeps it rendered,
since removing the owner would garbage-collect the Secret.

## `{{- range $consumer, $store := include "lance.databaseStoreRoles" . | fromJson }}`

THE CATALOG'S DATABASE CREDENTIALS, one Secret per consumer that keeps a pool (`files` in `lance.databaseConsumers`):
`<release>-database-catalog`, mounted into the catalog's pods, and `<release>-database-maintenance`, into maintenance's
(ADR 0230 §8, [[LH-614]]); the migration Job is issued its own in its process, and no Secret holds it. Each is
written by an ExternalSecret whose only source is a `VaultDynamicSecret` generator of the same name: the generator reads
`<postgres.catalog.credentials.mount>/creds/<release>-<consumer>` (`lance.databaseEngineRole`), and the store's database
engine answers each read with a new login role of its own, a member of the consumer's base role, which expires at its
lease's end (`postgres.catalog.credentials.ttlSeconds`) and is never renewed. `resultType: Data` hands the answer's
`username` and `password` to the template, which writes them as the Secret's keys beside `issued_at`, ESO's `now` as Unix
seconds at the render that called the generator: the files the process reads at each new connection, never through env,
and the credential's issue time, which its pool exports (`lakehouse.database.CREDENTIAL_ISSUED_FILE`) and
`DatabaseCredentialNotRenewed` judges. The stamp is the credential's own: a pod mounted later is written the same
credential's files anew, so the files' times are that mount, not the issue. `refreshInterval` is
`postgres.catalog.credentials.refreshSeconds`, which each pool is also given (`lance.databaseEnv`): every
refresh is a new credential, and ESO revokes none (the generator's cleanup is a no-op in ESO v2.10.0), so each lives its
lease out.

THE GENERATOR LOGS IN AS ITS CONSUMER, never as ESO: Kubernetes auth (`externalSecrets.kubernetesAuthPath`) to the
consumer's database store role (`lance.databaseStoreRoles`, `<release>-database-<consumer>`) with a token ESO requests
for the consumer's ServiceAccount (`serviceAccountRef`) and `openbao.identity.audience`. The role is bound to that account
alone, its policy grants that one `creds` path, and its tokens live as long as the credential, since the store revokes a
lease when the token that read it expires; so the store issues the catalog's credential to the catalog's identity and
maintenance's to its worker, each for its whole lease, and ESO's own role reads no database credential. The provider names the same server and CA as the SecretStore. Rendered in every mode: in
development the dev store's seed configures the engine, and in production the store's operator does
(docs/OPERATORS.md § 9). One per pool consumer of `lance.databaseConsumers`: the catalog, and maintenance while the
chart runs it. The role names they act as are held to their shape where the engine's statements are rendered
(`lance.databaseCredentials`).

## `name: {{ include "lance.fullname" . }}-infra-credentials`

THE INFRA TIER'S SECRET, for the pods that do not log in to the store and need the Postgres password: OpenFGA and its
migrate Job, each of which mounts it as a file and takes nothing from it through env ([[XC-081]]). Rendered only while
the chart runs OpenFGA (`openfga.enabled`). It carries `openfga-config.yaml`, OpenFGA's config file with the datastore
DSN assembled from the store's `postgres` password and `lance.postgresHost`, which `openfga run` and `openfga migrate` read from `/etc/openfga`
(OpenFGA v1.18.3 `cmd/root.go`). Its `sslmode` is `lance.postgresSslMode`: `disable` for the development fixture,
`verify-full` for the platform's server, verified against OpenFGA's image's trust store (a private CA is refused beside
the chart's OpenFGA, `lance.postgresCaConfigMap`). It holds no store credential: the object store's root has a Secret of its own
(below), so a pod that mounts this one for the database reads nothing that signs an STS token.

## `{{- if .Values.objectStore.enabled }}`

THE DEVELOPMENT STORE'S ROOT PAIR, `<release>-object-store-root`, rendered only with the dev store. On RustFS the root
secret signs every STS session token (GHSA-m77q-r63m-pj89, ADR 0168), so the Secret has exactly two readers, the
store (the rustfs fixture's `rootCredentials`) and the provisioning hook (`object-store-provisioning.yaml`), and ESO
fetches it from
`secret/object-store-root`, a path only ESO's store policy grants. BOTH HALVES come from
ONE object: the store mounts both as files from a non-optional secret volume, so a pair split across two sources is a
pod that cannot start rather than one that signs wrongly. No lakehouse workload reads a store key from this file or any
other: each one's store identity is its ServiceAccount token ([[XC-084]]). A platform's S3 has no such Secret here: its
operator holds its root and provisions rask's identities. `tests/chart/test_every_secret_in_the_dev_store_has_exactly_its_readers.py`
gates who reads it.

## `{{- if hasKey (include "lance.natsFiles" . | fromJson) "object-store-bus-creds" }}`

The development object store's NATS credential, a creds file: the static user `object-store` (values.yaml `nats.auth`),
which publishes each object write on `store.events`. A static user has its JWT and seed in the dev store as
`nats-user-object-store`, which the object store reads as a file, never an env value. The stream Job and every lakehouse pod are
session users and have no such file. The NATS fixture writes nats-box's `monitor` creds, the server's operator-mode
config and the stand-in signer's keys with its own ExternalSecrets.

## `apiVersion: external-secrets.io/v1`

A third party's credential, provisioned in the store by the operator (values.yaml `secrets`).
