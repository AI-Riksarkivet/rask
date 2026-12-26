# chart/templates/_helpers.tpl

A `define` that appears twice is no error: the last one wins. Define each name once.

## `{{- define "rask.name" -}}`

There are two families of helpers. `rask.fullname` comes from `fullnameOverride` and `lance.fullname` from the release name.
They agree only while the release is called `rask`, so install it under that name. Templates also write
`{{ .Release.Name }}-...` directly, so `lance.fullname` cannot simply use the other.

The label `app.kubernetes.io/name` is `rask` in one family and `lance-ns` in the other, so a selector of one never picks up
a pod of the other.

## `{{- define "rask.otelResourceAttrs" -}}`

`service.version` is the tag of the `lance-rest-catalog` image, or its digest where one is set, for the catalog and for
maintenance, since both run that image. It is read off the image's name, so it cannot differ from what the pod runs.

## `{{- define "rask.bootstrapRev" -}}r{{ .Release.Revision }}{{- end -}}`

BOOTSTRAP JOBS. A Job that another object must wait for before it can become Ready cannot be a Helm hook:

- As a `post-install` hook it runs only after `helm --wait` has seen every object Ready. Those objects wait for the Job, so
  the install times out.
- As a `pre-install` hook it runs before any object exists. It would wait for a database whose password the release has not
  yet created.

These Jobs are therefore plain objects, applied with everything else. Each waits for its own dependency, and `--wait` waits
for the Job and the servers at once.

A Job's spec cannot be changed, so the name carries the release revision. Each upgrade makes a new Job, and Helm deletes the
old one.

## `{{- define "lance.reconciledJob" -}}`

Argo CD renders every sync as revision 1 of an install, so a Job named after the revision always has the same name. A
changed Job would then fail to apply, and one removed by its TTL would count as drift. The Argo CD hook annotation avoids
both: Argo CD replaces the Job on each sync and leaves it out of its comparison. It ignores Helm's own hook annotations on
an object that carries this one.

Do not add a sync wave. A wave waits until the one before it is healthy, and the ExternalSecrets become healthy only once
a store is filled that this same sync starts.

## `{{- define "lance.devCredentials" -}}`

One Secret for each generated password. The External Secrets Operator (ESO) generates all keys of a Secret at once, so a
password added to a shared Secret would replace the ones the running stores already use.

## `{{- define "lance.catalogComponents" -}}["catalog","catalog-rows"]{{- end -}}`

The pod labels of the catalog's two Deployments. They share one ServiceAccount, so every list by identity names the catalog
once and every list by pod label names both.

## `{{- define "lance.databasePool" -}}`

The connections one pod holds, by its component. The sum over every pod and the pod's own environment both read it here.

## `{{- define "lance.maxConcurrentWriteBytes" -}}`

The one place that holds the rows pods' memory limit and the bytes of the writes they admit to each other. A burst of writes
would end pods sized too small for it, and that shows only under load, so the render refuses them. It reads the limit in `Mi`
and `Gi` alone and says so for another unit, since a limit it could not read would pass unchecked. With no limit set there is
nothing to exceed.

## `{{- define "lance.rollout" -}}`

No pod is removed before its replacement is Ready. Kubernetes' default takes away up to a quarter of the replicas first.

## `{{- define "rask.isRealDeployment" -}}`

True when the estate uses the platform's secret store, or when its images come from a registry other than this node's. Both
are facts a deployment cannot do without, so no one has to remember a flag.

## `{{- define "lance.databaseConsumers" -}}`

Who connects to the catalog's database. `files` means ESO delivers the credential as a mounted file, for a process that
keeps a pool. `process` means the process fetches it itself, which the migration Job does. Add a consumer here, and its
store role, its database role and its credential follow.

## `{{- define "lance.databaseStoreRoles" -}}`

Each consumer has a store role of its own, whose tokens live as long as the credential. The store revokes a credential when
the token that read it expires, so one read under an app's 15-minute token would end after 15 minutes.

## `{{- define "lance.databaseEnv" -}}`

Every connection acts as the consumer's base role. What the migration creates then belongs to that role, and the store can
drop an expired login role that owns nothing.

## `{{- define "lance.postgresCaConfigMap" -}}`

Refused beside `openfga.enabled` and `openbao.enabled`, because neither the chart's OpenFGA nor the development store can
mount the CA.

## `{{- define "lance.databaseCredentials" -}}`

The limit on `recycleSeconds` keeps a connection within the life of its credential. The connection may be opened on a
credential that is `refreshSeconds` + 120 s old, the 120 s being the kubelet's delay in updating the file. It may then be
used until `recycleSeconds` and one request deadline later.

A role name is written into SQL, and the mount into store policies, so both are held to a strict pattern.

## `{{- define "lance.databasePodSecurityContext" -}}`

`fsGroup: 10001` is the image's user, which can then read the credential's `0440` files. An `fsGroup` also changes the group
of the pod's projected tokens, so use this only where every process runs as 10001.

## `{{- define "lance.s3Endpoint" -}}`

Fails without a store. A default would name a Service that nothing serves.

## `{{- define "lance.platformStoreAddr" -}}`

The address must be `https`, because every service sends its ServiceAccount token to it.

## `{{- define "lance.vaultAddrFQDN" -}}`

For ESO, which runs in another namespace and cannot resolve the short Service name. The failure looks like an outage of the
store.

## `{{- define "lance.busEnv" -}}`

How a service connects to the bus: the address, the bus user and the file of the token it presents. The render refuses a
user with no inbox of its own, `_INBOX_<user>`, because no reply would reach it: neither the acknowledgement of a
publish nor a message it pulls.

## `{{- define "lance.busSessionSeconds" -}}`

Less than 600 s, the life of the token a pod presents, so that a renewal never presents a token about to expire.

## `{{- define "lance.natsTable" -}}`

`nats.auth.users`, and each entry of `flagged` whose value is on. A `flagged` key may name several values joined by `,`,
and all of them must be on.

## `{{- define "lance.natsSessions" -}}`

The bus users that have a ServiceAccount and so present a token. A client's row may not name an account the lakehouse
renders, nor `default`.

## `{{- define "lance.busConsumers" -}}`

Every durable consumer a service reads from. The stream Job creates them, and no service may.

`maintenance-arrival` starts with new messages only, because replaying old announcements would queue a pass for every table
written since.

`max_deliver` is one more than `maintenance.queue.maxDeliver`. When a pass kills its worker on the last delivery, JetStream
keeps the message, and that table takes no new task until the stream's one-day limit. The extra delivery lets a worker end
the message.

## `{{- define "lance.natsFiles" -}}`

ESO's policy grants all of these. This chart writes only `object-store-bus-creds`; the NATS fixture's ExternalSecrets write
the others.

## `- { name: OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER, value: "rask_service_account" }`

Names the entry point that adds the pod's token to every export (ADR 0215), `lakehouse.governed.otlp_identity`. It reads the
file at each request, so a renewed token is used at once.

## `- { name: OTEL_LOGS_EXPORTER, value: "otlp" }`

Logs leave through the OTel SDK. The label `lance.dev/logs: otlp` tells a collector that also tails pod logs that it would
see them twice. Such a collector must not drop every line of a labelled pod: a crash before the SDK starts, and uvicorn's
own errors, exist only in the pod's log. The development collector drops only lines that begin with
a date or with `{"time":`.

## `- { name: OTEL_METRIC_EXPORT_INTERVAL, value: "15000" }`

In milliseconds. A process exports once more when it stops, so what it counted since the last interval is not lost.

## `- { name: OTEL_TRACES_SAMPLER, value: "always_on" }`

The SDK's default follows the caller's `traceparent`, so a caller could switch off the trace of its own request.

## `- { name: OTEL_PROPAGATORS, value: "tracecontext" }`

The SDK's default also takes a caller's `baggage` header, and sends it on with every call the service makes.

## `- { name: OTEL_PYTHON_DISABLED_INSTRUMENTATIONS, value: "fastapi,sqlalchemy,system_metrics" }`

The service starts all three itself: on its FastAPI app, where it leaves the probes out, on its database engines, and on its
own process. The launcher's instrumentation (0.66b2) would trace every other app of the process too, probes included, would
log an error at each start because it does not accept SQLAlchemy 2.1, and would report the whole host from every pod.

## `- { name: OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED, value: "true" }`

Off by default. With it the SDK counts the spans and log records it dropped on a full queue
(`otel.sdk.processor.{span,log}.processed` with `error.type="queue_full"`) and each export
(`otel.sdk.exporter.{span,log,metric_data_point}.exported`). An export that got no answer carries `error.type` there. One the
gateway refused does not (opentelemetry-sdk 1.45.2): it is counted like one that was taken, and only
`otel.sdk.exporter.operation.duration` tells them apart, by `http.response.status_code`, which an export that was taken
does not carry.

## `- { name: OTEL_SEMCONV_STABILITY_OPT_IN, value: "http" }`

Without it the instrumentation reports `http.server.duration` in milliseconds under old label names, and the alert rules
and dashboards match nothing (opentelemetry-instrumentation-fastapi 0.66b2). It is read when the process starts.

## `{{- define "lance.preStop" -}}`

The sleep keeps the server running until the Gateway has stopped sending it requests.

## `{{- define "lance.deadlineGrace" -}}`

The preStop sleep, one whole request deadline and the teardown, so that every request in flight is answered before the pod
is killed.

## `{{- define "lance.spreadConstraints" -}}`

`DoNotSchedule` keeps replicas on different nodes, or losing one node could take the whole service down. A one-node cluster
still runs them all. `nodeTaintsPolicy: Honor` leaves out a node no pod may be placed on.

## `{{- define "rask.headerLimitArgs" -}}`

Limits what one request's headers may hold in memory. uvicorn's default parser keeps a header of any length until it ends,
before anybody is asked who sent it. The `h11` parser answers 400 and closes the connection once 64 KiB of an unfinished
header have arrived. Its own default of 16 KiB is too little for a token that names many groups beside a long query.

## `{{- define "rask.proxyHeaderArgs" -}}`

Set `forwardedAllowIps` to the pod network of the Gateway. The default trusts only the pod itself, so every caller would
appear under the Gateway's address. `*` is refused, because any client could then choose the address it is seen under.

## `startupProbe:`

The catalog answers no `/livez` until it has started, which includes logging in to the secret store. The startup probe
allows 300 s; without it the liveness probe would kill a pod that waits for a slow dependency.

`/livez` checks no dependency, so an outage elsewhere never restarts the pod. `/readyz` does check them.

## `{{- define "lance.rootlessSecurityContext" -}}`

For an image that declares no user of its own. `runAsNonRoot` alone would refuse it.

## `{{- define "lance.rootSecurityContext" -}}`

For the `nats` CLI, which answers `could not load schema` under any other user than root (nats-box 0.14.5 and 0.19.7). Do
not use it for an image that can run as another user.

## `{{- define "lance.tmpMount" -}}`

The one writable directory of a container with a read-only root filesystem. The size limit protects the node: without it one
pod could fill the disk, and Kubernetes would then evict other pods too.

## `{{- define "rask.image" -}}`

`image.repository` is required because a bare name means Docker Hub. For images loaded into the node by hand, set
`image.localImages`.

The most specific setting wins, and a digest wins over any tag: `digests.<name>`, `digest`, `tags.<name>`, the caller's
tag, `tag`. `image.localImages` leaves the digests out.

## `{{- define "lance.governedAuthAck" -}}`

A service refuses to start with authentication off unless this variable says it is meant. Render it wherever
`auth.enabled` is false; `prod-credentials.yaml` refuses a real deployment that does.

## `{{- define "lance.subjectOf" -}}`

The name every grant, author and signature uses for a ServiceAccount: `kubernetes~system:serviceaccount:<namespace>:<name>`
(ADR 0156).

## `{{- define "lance.objectStorePolicy" -}}`

What each workload's store identity may do.

- `catalog`: everything, because each session it vends is cut down from this. The version actions are for deleting a
  warehouse's bucket, which S3 refuses while a version is left in it.
- `maintenance`: list every bucket, and read each table's manifests, refs and transactions. It reads no table's data and
  writes nothing, so a compromised pod cannot read rows or undo an erasure. A `*` in a pattern also matches `/`, and a
  writer may name a data directory `_versions`, so each of those patterns ends in a file suffix that no data file has. The
  namespace index, `__manifest`, is itself a Lance dataset and is read whole. The bare `_versions` and
  `tree` are there because pyarrow asks for them before it lists a directory, and a refusal there is an error.

## `{{- define "lance.objectStoreSessionEnv" -}}`

The STS endpoint must be named, or boto3 sends the token to AWS's public STS. AWS uses the role, and a store that picks the
policy by the token's subject ignores it.

## `{{- define "lance.objectStoreCa" -}}`

Two variables name the same file. boto3 reads `RASK_S3_CA_BUNDLE`, while pylance and pyarrow read only `SSL_CERT_FILE`
(pylance 15.0.0, pyarrow 26.0.1). `SSL_CERT_FILE` replaces the trusted roots of the whole process, the connection to
Postgres included, so the bundle must also hold the public roots.

## `{{- define "lance.saVerifier" -}}`

What the catalog needs to verify a ServiceAccount token. Any account of the cluster may present one, and OpenFGA alone
decides what it may do. With a public issuer no fetch token or cluster CA is mounted.

## `{{- define "lance.oidcIssuer" -}}`

The issuer must be `https` unless the development Dex is used. The services fetch the keys they check tokens with from it,
so over `http` anybody on the path could supply their own.

## `- { name: RASK_OIDC_ALLOW_INSECURE, value: {{ ternary "true" "false" $root.Values.dex.enabled | quote }} }`

Tied to `dex.enabled`, never to the scheme of the issuer: a production render that kept an `http` issuer by mistake must
not switch the check off.

## `- { name: RASK_OIDC_IDP_ID, value: {{ include "lance.oidcIdpId" $root | quote }} }`

How a caller is named (ADR 0208). A person is `<idp-id>~<subject>`, and a client that signs in as itself is
`<idp-id>-client~<client id>`.

- `RASK_OIDC_SUBJECT_CLAIMS`: claims to read before `sub`, for a provider whose `sub` is not a stable id.
- `RASK_OIDC_CONNECTORS`: for a Dex in front of several providers, the idp id of each connector. A connector it does not
  name is refused.
- `RASK_OIDC_CLIENT_MARKER`: the claim that marks a client's own token, where its `sub` is not the client id.
- `RASK_OIDC_PROVIDERS`: further issuers, each with the same settings.

## `{{- define "lance.oidcIdpIdFormat" -}}`

Refuses `kubernetes` and any id ending in `-client`. A person named under one would be taken for a machine.

## `{{- define "lance.oidcConnectors" -}}`

With the development Dex its own connector `local` is added as `dex`, unless the values name one or set `subjectClaims`.

## `{{- define "lance.oidcProviders" -}}`

Refuses what the service would refuse at boot, so that a bad entry stops the release and not the pods.

## `{{- define "lance.bootstrapAdmin" -}}`

The first administrator must be a person, `<idp-id>~<subject>`. A bare name could never be proved by a token.

## `{{- define "lance.fgaWriters" -}}`

OpenFGA does not check who writes which tuple, so an account that may write one may write any. Only the catalog does, and
every other service asks it (ADR 0197).

## `{{- define "lance.fgaEstateRoles" -}}`

The roles the release's own accounts hold on the estate. Maintenance is `reclaimer`, for the trash doors, and `reconciler`,
for the grant doors. The operator is `operator`, which may declare projects, warehouses, roles and grants (ADR 0235). A
client's roles are not declared here.

## `{{- define "lance.ownAccounts" -}}`

Built from the accounts the release renders. A name prefix would not do, because a client's account may carry the same one.

## `{{- define "lance.governedFgaPins" -}}`

The store id is optional; without it the services find the store by name. No model id is set, because each service uses the
model of its own image (ADR 0082).

## `{{- define "lance.bootstrapJobDeadline" -}}`

Every Job that waits for something in a loop needs this. A pod stuck in its loop never fails, so `backoffLimit` never counts
and the TTL never starts, and the Job runs for ever. Only `activeDeadlineSeconds` ends it.

## `{{- define "lance.secretNamePattern" -}}^[a-z0-9][a-z0-9-]{0,252}${{- end -}}`

A secret's name becomes part of a path in a store policy. A wildcard or a `/` in it would widen that policy.

## `{{- define "lance.storeReads" -}}`

Which secrets each app reads (ADR 0169). The store policies, the pods' settings and the network policy follow from this
table, so a new read is added here.

The catalog reads every signer's public key whatever `signing.doors`, `catalog.controlEmit` and `auth.enabled` say. Its relay
verifies each owed event before it publishes it, and stops at the first one whose signer's key it cannot read.

A client's entry in `openbao.externalReaders` may name only `nats-user-<app>`, `<app>-<name>` and `signing-public-<name>`.
The store grants by name, so every refusal below keeps a client from reaching a name that belongs to somebody else.

## `{{- define "lance.esoReads" -}}`

What ESO reads for the pods that do not log in to the store: the chart's own ExternalSecrets and those of the NATS and
postgres fixtures.

## `{{- define "lance.storePolicy" -}}`

Read access to each named secret, and to the token's own details. The roles leave out the store's default policy, which
would otherwise grant the second.

## `{{- define "lance.storeTokenSeconds" -}}`

Between a minute and an hour, the range a service accepts at login. A service looks every 15 s whether half its token's life
is over, so a shorter one could expire first. A leading zero is refused because Helm would read the number as octal.

## `{{- define "lance.storeCaConfigMap" -}}`

Python checks a certificate against the roots it ships with, so a private CA must be named here even if the node trusts it.
Refused beside the development store, which serves plain HTTP.

## `{{- define "lance.storeAudience" -}}`

A role without an audience admits any token of its ServiceAccount, one meant for another service included, so a blank one
stops the render.

## `{{- define "lance.secretReaderComponents" -}}`

The pod labels of everything that logs in to the store. The rows pods, the maintenance worker and the migration Job are
added by name, because their labels differ from their app ids.

## `{{- define "lance.allocatorEnv" -}}`

glibc allows a number of memory arenas based on the host's cores and does not see the container's CPU limit. On a 64-core
host a one-CPU pod grew dozens of them and stayed at its memory limit. Two arenas, because a single one would make every
thread wait for one lock.

Both thresholds are set, because glibc raises them itself as a process frees larger blocks: to 32 MB for the block it asks
the system for, and to twice that for the free memory it keeps at the top of a heap. A request over large values would then
leave its memory with the process, and the next one would be added to it. Setting either one stops glibc from raising them.

## `{{- define "lance.signers" -}}`

Who signs events: the identity, the name of its key, the app and the kind of control event it may sign. The key is named
after the ServiceAccount, because the identity holds `~` and `:`, which a secret name cannot.

## `{{- define "lance.delegatorIdentities" -}}{{- include "lance.saSubject" (list . "catalog") -}}{{- end -}}`

Who may sign in a person's name: the catalog, which has verified that person's token.

## `{{- define "lance.maintenancePlatformBuckets" -}}`

Buckets that no warehouse claims, which the drift report must therefore not count: the platform's own and those in
`catalog.multibase.dataBases`. One left out is reported in every audit and keeps the trash purge from running.

## `{{- define "rask.catalogPublicPrefix" -}}`

Used by the route and by the catalog, which strips it. `route.yaml.md` explains why the route does not.

## `{{- define "rask.lineageDatasetNamespace" -}}`

The catalog and maintenance must name a table alike, or lineage shows it twice. The name is the release's first public
hostname with the catalog's prefix, so two estates' tables stay apart. Without a hostname it is the catalog's Service.

## `{{- define "rask.apiRoutes" -}}`

The published paths of each service. `route.yaml` and `network-policy.yaml` both read it. A new root route of a service is a
path added to its row.

## `{{- define "lance.databaseConnections" -}}`

A pod never closes an idle connection in its pool, so every pool is counted full. When an autoscaler adds pods, their pools
together can use up the server, and then every door answers 503.

Each holder is counted at the most pods a rollout runs at once:

- the catalog: its most replicas plus a quarter, each with its pool and one login for readiness; one login for each of its
  nine timers; and one for the migration Job;
- the rows pods: their most replicas plus a quarter, each with its pool and one login for readiness;
- the maintenance worker: its replicas plus one, each with its pool and one login for readiness;
- the chart's own OpenFGA: its replicas plus a quarter, each with `openfga.datastore.maxOpenConns`, and one for its migrate
  Job.

`postgres.reservedConnections` is for the rest: the slots the server keeps for a superuser, the secret store's database
engine and an operator's `psql`.

## `{{- define "lance.fgaListDeadline" -}}`

OpenFGA takes the value as a duration and the catalog as a number, so write it as seconds with an `s`, such as `3s`
(ADR 0237).
