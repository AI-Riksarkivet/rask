# The rustfs fixture

Not for production. This is the development object store's server (ADR 0168). rask's chart renders no object store: it
reaches this one at `<release>-rustfs:9000`, and on a platform it names the platform's S3 in
`objectStore.externalEndpoint`. The sections below say why `chart/templates/rustfs.yaml` is written as it is, each headed
by the template line it explains. How rask uses RustFS, its trust model and its traps are in the skill
`.claude/skills/rask-rustfs`.

## `required "rootCredentials ...`

Without a root pair RustFS starts on `rustfsadmin`/`rustfsadmin` and only warns. So the render refuses an empty Secret
name, and the volume below is not optional: a missing Secret holds the pod in `ContainerCreating` instead of starting a
store that anyone can administer.

## `$labels`

Keep these labels. rask's NetworkPolicy admits the data plane to pods that carry
`app.kubernetes.io/component: rustfs`, so another component name cuts it off.

## `kind: Service`

The S3 endpoint every consumer resolves (`lance.objectStoreHost`). It publishes S3 only: the console is off and has no
port. The NodePort lets a client outside the cluster reach the store at the address the catalog hands out. RustFS serves
S3, its admin API and its internal calls on this one port, so no NetworkPolicy can separate them. What protects the admin
API is IAM alone, and no rask identity holds an `admin:*` action.

## `clusterIP: None`

A StatefulSet names a headless Service as its `serviceName`. One replica needs no peer names.

## `kind: StatefulSet`

A StatefulSet of our own, because the official chart passes the root pair as environment variables, always publishes the
console's port and defaults to 16 volumes, and the operator is a pre-release. A claim made by `volumeClaimTemplates` stays
when the pod is replaced and after `helm uninstall`.

## `replicas: 1`

One server with one drive (`RUSTFS_VOLUMES=/data`), so there is no redundancy; a fixture needs none. RustFS refuses several
paths on one device unless a bypass is set, and the bypass stays unset. A store of one drive can never be expanded: to
leave it, copy its data over S3.

## `securityContext:`

10001 is the user of the image, which owns the data. A volume it cannot write stops the server at start with
`Permission denied (os error 13)`, so `fsGroup` is set here together with the user.

## `image:`

The upstream image that the Dagger lanes also run, pinned by digest because RustFS publishes no signature. After a new
version, run the lanes that write to it: 1.0.0-alpha.60 refused a multipart upload of pyarrow's.

## `RUSTFS_ACCESS_KEY_FILE`

The root pair is mounted as files from the Secret `rask-object-store-root`, which ESO writes from rask's development
secret store. In the environment it would be readable in `kubectl get statefulset -o yaml` and `helm get manifest`. The
image's entrypoint reads the first line of each file and refuses an empty one. The root secret also signs every session
token of the store, so only this pod and rask's provisioning hook read it.

## `RUSTFS_CONSOLE_ENABLE`

The console is on by default and the image answers CORS for any origin, so it is off. `RUSTFS_CHECK_UPDATE=false` stops a
call to `version.rustfs.com` at start. An empty `RUSTFS_OBS_LOG_DIRECTORY` sends the logs to stdout, where `kubectl logs`
and the Collector read them; by default the image writes them to `/logs`. Profiling is off.

## `{{- with .Values.identityProvider }}`

The store's one identity provider is the cluster's ServiceAccount issuer (ADR 0170). The catalog holds no store key: it
exchanges its projected token for a session at the store (`AssumeRoleWithWebIdentity`). k3s serves its discovery document
and keys only to a caller with a token, so the store reads them from rask's issuer mirror
(`<release>-issuer-mirror:8080`), named as `configUrl` beside the cluster's real issuer, which RustFS requires the document
to name. `HIDE_FROM_UI` makes it a provider for workloads, with no browser login. The mirror has a private address, so its
origin is the one outbound address the store may call (`RUSTFS_OUTBOUND_ALLOW_ORIGINS`).

The token's subject chooses the policy. With `CLAIM_NAME=sub` and no `ROLE_POLICY`, a verified token gets the policy its
subject names, and a token whose subject names none is refused, so only an account rask's provisioning hook wrote a policy
for is let in. A `ROLE_POLICY` would be granted to every token the issuer signs for the audience, and any pod of the
cluster can ask for one. `scripts/rustfs_web_identity_measure.py` measures this against a stand-in issuer.

When the issuer's document cannot be read at start, RustFS tries again in the background, so the store starts before
rask's mirror does.

## `livenessProbe:`

`/health/live` answers while the store is still starting, `/health/ready` only once it takes requests. To ask whether the
store is back, read `/health/ready`.

With store events on, the liveness probe also restarts the store after its bus credential is issued again. RustFS reads
`nats.creds` once, at start, so after a new credential it keeps presenting the old one, is refused, and publishes no
store event. `postStart` records the credential's digest in `/tmp/bus-credential-at-start`, and the probe fails once the
mounted file has another.

## `name: tmp`

A bounded `emptyDir`. An unbounded one takes the node's own storage, so a runaway write would evict every pod on the node.

## `storageClassName: {{ . | quote }}`

An empty `storageClassName` turns dynamic provisioning off, so an empty value renders no field and the cluster's default
class applies.
