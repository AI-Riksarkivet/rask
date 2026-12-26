# Deployment

rask uses a **Helm chart at `chart/`** as the single deploy artifact for both
local k3s and production Kubernetes. The chart is the product (ADR 0153): it
renders rask's own services and the objects they need, and installs no
operator or control plane. Those are prerequisites the platform runs, each in the
sections below; development installs them from `deploy/fixtures`, each its own
release, before rask's (`make k3s-up`).

## Prerequisites: the External Secrets Operator and a secret store

The chart takes **no credential as a value** ([[XC-004]]). Every secret lives in a store (the platform's
Vault or OpenBao in production, the dev OpenBao fixture in development; the next section) and reaches a pod
from it: a lakehouse service reads its own under its own login to the store, and every other pod gets an ExternalSecret. So the **External Secrets
Operator is a prerequisite**, platform-run like the store, and rask never installs it.
Install it on its own release first, at the version `deploy/fixtures/external-secrets/fixture.env` names (the one
rask is tested against; that fixture is also the development install `make k3s-up` runs).

Without it, `helm upgrade` and `make k3s-up` fail at render time with a message naming the operator. A
cluster-less `helm template` states the APIs it targets: `--api-versions external-secrets.io/v1/ExternalSecret` and
`--api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret` (the generator that issues the catalog's database credentials, in every mode), plus
`--api-versions generators.external-secrets.io/v1alpha1/Password` for the dev OpenBao, whose credentials ESO's Password
generator creates in-cluster. A credential passed as a value is refused.

## Prerequisite in production: the secret store

The chart renders no secret store ([[XC-149]], ADR 0153). `deploy/values-prod.yaml` sets `openbao.enabled: false`,
and the deployer names the platform's Vault or OpenBao as `openbao.externalAddr`, over https: every service sends its
tokens to it, so the render refuses an http address. Its certificate is checked against public roots,
or, for a store under a private CA, against the CA the ConfigMap `openbao.ca.configMap` holds, which the chart mounts
into each service and names to ESO's SecretStore. Under the production NetworkPolicy, `openbao.egress`
states the store's addresses, and the rule admits only the pods that read it (`lance.secretReaderComponents`). The
render refuses either one empty.

Two kinds of identity read it, each through the store's Kubernetes auth method at `externalSecrets.kubernetesAuthPath`
([[XC-165]], ADR 0169). Each app logs in as its own ServiceAccount, to the role `<release>-<app id>`, presenting a token
the kubelet projects for `openbao.identity.audience` (`rask-openbao`) into its pod, so no store token exists to deliver
or rotate. The service itself logs in for the secrets its code reads (KV v2 under `externalSecrets.kvMount`), holds the
store token that returns in memory and logs in again inside its lifetime, or as soon as the store answers that it no
longer honours that token ([[XC-199]], `lakehouse.governed.secrets`). It takes a token whose lease is a minute to an
hour, and the render refuses an `openbao.identity.tokenTtl` or `tokenMaxTtl` outside that range. Each role's policy
grants its token the question about itself (`auth/token/lookup-self`, as the rendered policy documents do): a service
asks it of the login it has just made, and its start fails closed while the store refuses it. ESO's SecretStore
`<release>-vault` logs in as the role `externalSecrets.role`, bound to ESO's ServiceAccount.

THE ROLES AND POLICIES THE PLATFORM'S STORE MUST HOLD. The chart renders them in every mode, as the documents the dev
store's seed applies (`<release>-secret-store-identities`, keys `role-<name>.json` and `policy-<name>.json`):
one role per app that reads the store, `<release>-<app id>`, bound to that app's ServiceAccount in the release's namespace,
taking only the projected audience, and holding one policy that reads exactly the secrets the app reads
(`lance.storeReads`), plus ESO's role and its policy, which reads exactly the secrets the chart's ExternalSecrets name.
A service logs in to the store before it serves,
whichever secrets it goes on to read, and one the store never admits fails its own start closed once its boot budget
(about two minutes) is spent; with the store named it also refuses to start on an object-store key pair, which no
acknowledgement lifts.

THE SECRETS THE STORE MUST HOLD. Nothing seeds the platform's store and no credential is a chart value, so an
unprovisioned secret is a fail-closed outage at first use, not a fallback. Each secret has exactly the readers it is for:
- No object-store credential is a secret ([[XC-083]], [[XC-084]], ADR 0170, ADR 0197). Every lakehouse workload that
  reaches the store (the catalog and maintenance) projects a token for
  `objectStore.identity.audience` and exchanges it through STS `AssumeRoleWithWebIdentity`; the object store trusts the
  cluster's ServiceAccount issuer for that audience and grants each account's subject,
  `system:serviceaccount:<namespace>:<release>-sa-<component>`, the policy the ConfigMap
  `<release>-object-store-identities` declares under `<release>-sa-<component>.json`. A platform store's owner provisions
  that trust and those policies; on AWS it is an IAM OIDC provider and one role per account
  (`objectStore.identity.roleArns.<component>`), its trust policy naming the subject and its permission policy the
  ConfigMap's document.
- `postgres` (field `password`), read by ESO for OpenFGA's connection string while the chart runs OpenFGA, and in
  development for the `postgres` fixture's server.
- No database password is a secret a pod reads (ADR 0230 §8, [[LH-614]]). The store's database secrets engine at
  `postgres.catalog.credentials.mount` holds a connection to the catalog's database as the issuer role
  (`postgres.catalog.roles.issuer`) and one engine role per consumer, `<release>-catalog`, `<release>-migrator` and
  `<release>-maintenance` (while the chart runs maintenance), each the document `database-role-<engine role>.json` of the ConfigMap
  `<release>-secret-store-identities`; ESO's `VaultDynamicSecret` generators read `<mount>/creds/<release>-catalog` as
  the catalog's identity and `<mount>/creds/<release>-maintenance` as maintenance's, each through its store role
  `<release>-database-<consumer>`, whose tokens live as long as the credential, into their credential files. The
  migration Job logs in to `<release>-database-migrator` itself, is issued `<mount>/creds/<release>-migrator` for the
  one migration, holds it in memory and ends its login when the migration ends. The
  base roles, the issuer and the database are the platform DBA's, the engine's connection the store operator's
  ([OPERATORS.md](../OPERATORS.md) § 9).
- `commit-id-key` (field `key`, 32 random bytes as hex), read by the catalog alone: the key it derives every
  announcement's run id under (LH-497). It is never rotated, and the catalog is not Ready until it reads one.
- For every signer (`lance.signingKeys`), named by its ServiceAccount, `<release>-sa-<component>`: `signing-public-<name>`
  (field `keys`, read by that signer and every verifier) and then `signing-key-<name>` (field `seed`, read by that signer
  alone), described in values.yaml
  `signing:`; the render refuses the platform's store until its operator created them and `signing.provisioned` says so.
- `nats-user-<user>` per STATIC user of values.yaml `nats.auth` (a row with no `serviceAccount`: `monitor` and
  `object-store`, read by ESO, and a client's own, read by that client's login), and `nats-route` (and `nats-server` and
  `nats-callout`, in operator mode). A session user (a row with a `serviceAccount`: every lakehouse pod and the stream
  Job) has no secret: it presents its projected ServiceAccount token to the bus. `nats.auth.provisioned` attests that the
  platform's signer admits each session user and that the static users' secrets exist.
- No telemetry credential is a secret: each service presents its pod's ServiceAccount token for
  `observability.identity.audience` to the platform's OTLP gateway (ADR 0215). A multibase data base holds none: it is its
  tables' storage on the estate's store, reached under the catalog's own identity ([[LH-286]]).

No secret holds a store root: rask presents none in production, and on the dev store the root sits at
`object-store-root`, which only ESO reads, for the store and its provisioning hook (ADR 0168). The dev seed
(`chart/templates/openbao-seed.yaml`) writes the same list into the dev store; keep the two in step.

The store holds no IdP client secret. The lakehouse's audience (`auth.oidc.audience`) is a client nobody signs in as,
so its secret is given to no service. The object store holds none either: verifying a web-identity token needs only the
client id, and RustFS reads an OIDC client secret from env alone (no `_FILE` variant,
`.claude/skills/rask-rustfs/references/security.md` § Web identity), so a store given one would carry a credential in
its environment.

## Prerequisite: NATS JetStream

Every event rask moves rides **NATS JetStream, a prerequisite** (ADR 0153) the platform runs, and ADR 0199 makes it the lakehouse's one bus. Each service opens a connection of its own, as its own bus user (`lakehouse.events.bus`, nats-py), presenting its pod's ServiceAccount token and holding no bus credential. The catalog alone publishes on the commit topic (`lineage.events.v1`) and the control topic, maintenance's events among them, which maintenance writes as rows the catalog's relay sends. Each catalog replica follows `CATALOG_CONTROL` by reading it by sequence, and serves the commit feed by reading `LINEAGE` the same way. Maintenance's work queue, schedules, the store's change events and the write-event lane (`maintenance-arrival`) go through nats-py as the bus user `maintenance-worker` (ADR 0198 decision 5). The chart
renders no server; it renders what is rask's: the address its clients dial, the stream and durable consumer
definitions (the stream Job, which declares them on the bus as the `admin` user, converges each to its declared config,
and after the sync removes the consumers of this release that git no longer declares), and the bus users
(`nats.auth.users`, one per connection a service opens). Name
the bus in `nats.url` (the render refuses without it, and refuses a scheme other than `tls://` on a real deployment, since each pod's token crosses in `CONNECT`), and the CA its certificate chains to in `nats.ca.configMap` when it is a private one. The chart renders each session user's ServiceAccount and subjects as ConfigMap `<release>-nats-permissions` for the bus's signer; a store the chart does not seed needs the signer and the static users' `nats-user-<user>` provided by the platform and attested with `nats.auth.provisioned` (docs/OPERATORS.md § 7).

What the bus must provide, and the version rask is tested against, are in `deploy/fixtures/nats` (the development
install `make k3s-up` runs, release `nats`, Service `rask-nats` in rask's namespace): NATS 2.15.2; JetStream on a file
store; a cluster of at least `nats.streamReplicas` nodes (three); TLS on the client port; operator mode with one APP
account holding JetStream and every rask user, and an AUTH account whose auth callout is the platform's signer. A
lakehouse pod's connection presents its ServiceAccount token (audience `nats.auth.audience`), and the signer answers with
a session as that pod's bus user that ends within `nats.auth.sessionSeconds`, signed by the user's scoped signing key so
the bus enforces the row of `nats.auth.users`. The development install runs this with a stand-in signer
(`deploy/fixtures/nats`, `nats.auth.server`).

## Prerequisite: an OTLP gateway, with `observability.enabled`

Each lakehouse service exports its telemetry as itself, and the chart renders no Collector (ADR 0215). With
`observability.enabled` the platform provides an **OTLP/HTTP gateway** at `observability.export.endpoint` that
verifies ServiceAccount tokens of `observability.identity.audience` (default `rask-otlp`) signed by the cluster's
issuer, routes the `lance.audit` instrumentation scope to a store that refuses unauthenticated writes and deletes, and
admits that scope only from the lakehouse's own ServiceAccounts (`system:serviceaccount:<namespace>:<release>-sa-catalog`, `-sa-maintenance`), since any ServiceAccount of the cluster can ask for a token of the audience.
Development's is the observability fixture's Collector; see *Observability* below.

## Prerequisites in production: encryption between pods

The release's own pods reach each other over plain HTTP inside the cluster: maintenance presents its
`rask-catalog` ServiceAccount token to the catalog's Service. **Encrypting traffic between pods is the platform's**
(ADR 0220): the CNI's transparent encryption (Cilium's WireGuard or IPsec) or a service mesh with mTLS. rask renders no
certificate for its own Services. On a cluster that encrypts nothing between pods, a party able to read the pod network
can replay a first-party token against its one audience for up to its ten-minute life. Every hop that leaves the
release is `https://` or `tls://`, and the render refuses a real deployment that names a plaintext one.

## Prerequisites in production: the platform's Postgres, and OpenFGA

The chart runs no Postgres (ADR 0228) and always names one: **the catalog keeps its governance records in a database
of its own on the platform's Postgres** (ADR 0230), at `postgres.externalHost` (`postgres.port`), or in development the
`postgres` fixture (`postgres.enabled`). The platform's DBA creates the database `postgres.catalog.database` (`catalog`)
and its three base roles and the issuer `postgres.catalog.roles` (`rask_migrator`, `rask_catalog`, `rask_maintenance`,
`rask_issuer`) with the statements
[OPERATORS.md](../OPERATORS.md) § 9 lists; the release's migration Job applies the schema, and a catalog pod refuses to
start against a schema behind its image, or one whose floor, the oldest image it still serves, is above it. Under the
production NetworkPolicy, `postgres.egress` admits the pods that dial it (the catalog, its rows pods, its migration Job,
maintenance, and OpenFGA with its migrate Job while the chart runs OpenFGA). It
must serve TLS with a certificate valid for `postgres.externalHost`: the catalog, maintenance and the migration Job dial
it `verify-full`, against the image's trust store or the CA `postgres.tls.ca` names, and the chart's own OpenFGA, while
the chart runs it, against its image's. Its availability and backups are the platform's.

The chart can run OpenFGA (the `openfga` subchart), its store on the same Postgres. **Production names the platform's
OpenFGA** ([[XC-132]], ADR 0153), and `deploy/values-prod.yaml` turns both the chart's OpenFGA and the development
Postgres off (`openfga.enabled: false`, `postgres.enabled: false`):

- `auth.fgaApiUrl` is the platform's OpenFGA HTTP API, https on a real deployment. Every FGA client and the `openfga-model`
  hook dial it. Each one presents its projected ServiceAccount token: audience `rask-openfga`, issuer
  `auth.serviceAccountIssuer`, subject `system:serviceaccount:<namespace>:<release>-sa-<component>`. The platform's
  OpenFGA takes OIDC against that issuer, fetching its keys from the cluster's ServiceAccount JWKS. rask's issuer
  mirror and subject ConfigMap serve only the in-chart OpenFGA. The subjects to admit are the ones
  `lance.openfgaSubjects` (chart/templates/_helpers.tpl) computes:
  `<release>-sa-catalog` and `<release>-sa-hooks`.
- A deployment that runs the chart's OpenFGA (`openfga.enabled: true`) names the platform's Postgres in
  `postgres.externalHost`, which then also needs the `postgres.database` database (`openfga`) owned by
  `postgres.user`. Its password is the secret store's `postgres` secret (field `password`), which ESO
  delivers into OpenFGA's config file. No chart value carries it. A real deployment's render refuses
  `postgres.enabled` there.

The render refuses `auth.fgaApiUrl` empty with `openfga.enabled` off, and `postgres.externalHost` empty with
`postgres.enabled` off. Under the production NetworkPolicy (default-deny egress), every endpoint the platform serves outside the namespace takes its own egress rules, admitting only the pods that dial it: the API server its endpoints in `networkPolicy.apiServerEgress`, a public ServiceAccount issuer its addresses in `auth.serviceAccountIssuerEgress` (with `auth.serviceAccountIssuerPublic`), an external OpenFGA its addresses in `auth.fgaEgress`, the secret store in `openbao.egress`, the OTLP backend in `observability.export.egress`, the S3 and its STS in `objectStore.egress`, the NATS bus in `nats.egress`, the IdP in `auth.oidc.egress`, and the Postgres in `postgres.egress`. The render refuses every one left empty, in one message naming them all ([[XC-202]]); `networkPolicy.extraEgress` takes a rule for an endpoint none of them names. Every such rule names its `to` peers: the render refuses one that admits every destination. The Postgres, its availability and its
backups belong to the platform, and rask ships no database backup.

## Development stand-ins

A real deployment brings its own identity provider, object store and secret store, and the chart takes them by
reference (`auth.oidc.issuer`, https, and the lakehouse's own `auth.oidc.audience`, which the IdP
issues to the clients it trusts; `objectStore.externalEndpoint`, https, its private CA, if it has one, in a bundle beside
the public roots in the ConfigMap `objectStore.ca.configMap`, with the store trusting the cluster's
ServiceAccount issuer for `objectStore.identity.audience` and holding each workload's canned policy from
`<release>-object-store-identities`; `openbao.externalAddr`, https).
A real deployment's render also refuses authentication off and every other platform address it
names over http (`vending.endpoint`, `observability.export.endpoint`), each with what
would cross it (`chart/templates/prod-credentials.yaml`, [[XC-184]]).
Development runs stand-ins from `deploy/fixtures` (ADR 0153), and the chart renders none of them:

- **Dex** (`deploy/fixtures/dex`, release `dex`, Service `rask-dex`): the OIDC issuer with the demo users and rask's
  static client. `dex.enabled` says the estate uses it: the cluster route serves it at `/dex`, and a real
  deployment's render refuses it.
- **RustFS** (`deploy/fixtures/rustfs`, release `rustfs`, StatefulSet and Service `rask-rustfs`, ADR 0168): the S3
  store, one replica on the claim `data-rask-rustfs-0`, S3 on 9000 and the dev NodePort 30900, the upstream
  `rustfs/rustfs` image pinned by digest. `objectStore.enabled` says the estate uses it: rask's dev store issues its
  root pair (`object-store-access-key`/`object-store-secret-key` in `rask-object-store-root`, through ESO from
  `secret/object-store-root`, which no service's store policy names), which the server reads as files, never env; rask's
  provisioning hook (`object-store-provisioning`, on rask's own image) creates its buckets and writes each identity's
  policy (`<release>-object-store-identities`) through RustFS's admin API, and its pruning run removes every user and
  rask policy git does not declare. Its server starts once
  rask is installed, so the fixture install does not wait for it. The root secret signs every STS session token, so
  the chart hands it only to the store pod and the provisioning hook (`rask-rustfs` § 3), and in the dev store only ESO's
  login reads it (ADR 0168, ADR 0169).
- **OpenBao** (`deploy/fixtures/openbao`, release `openbao`, Deployment and Service `rask-openbao`): the in-memory secret
  store. `openbao.enabled` says the estate uses it, and a real deployment's render refuses it. Its server starts
  uninitialized, not in dev mode (which prints its root token and unseal key to its log), and the seed beside it
  initializes it: the init's root token mints the store's administrator under an id the fixture generates in-cluster
  (`rask-openbao-root`, mounted into the seed alone), and is revoked, and the unseal key stays on the seed's memory
  volume. What goes into it stays rask's: the chart renders the seed scripts into `<release>-openbao-seed` (the dev
  credentials, every signing identity's Ed25519 pair, the bus trust root and users) and the store's roles and policies
  into `<release>-secret-store-identities` (a role and a policy for each identity that reads the store), and the
  fixture's pod runs the scripts beside the server and applies the documents.
- **Postgres** (`deploy/fixtures/postgres`, release `postgres`, StatefulSet and Service `rask-postgres`): stock
  `postgres:19.0` pinned by digest, holding OpenFGA's database `openfga` (owned by the role `lance`) and the catalog's
  `catalog` with its three base roles and the issuer, which the fixture's provisioning Job (`rask-postgres-provision-r<n>`,
  `files/provision.sql`) converges on every install of the fixture. The superuser's password is the dev store's
  `postgres` secret, delivered by its own ExternalSecret `rask-postgres-auth`, and the issuer's is its `database-issuer`
  secret; the base roles have none. `postgres.enabled` says the estate uses it, and a real deployment's render refuses it. It has no backup.

## Local deploy (k3s)

```bash
make k3s-install      # one-time: k3s + helm (sudo)
make dev-registry     # one-time: the image registry; restarts k3s (sudo)
make dagger-engine    # one-time: a Dagger engine that may push to that registry
make k3s-build        # build the images git pins that the registry lacks
make k3s-up           # the fixtures (FIXTURES), then rask's release
make k3s-operator     # the rask operator
make k3s-tenants      # the tenants git declares (deploy/tenants)
make k3s-down         # uninstall rask's release; the fixtures and volumes stay
```

The registry listens on the node's port 5000. An image is built from the commit its tag names, and
`deploy/operator/values-local.yaml` pins the operator's.

On an empty cluster each part waits for the one before: the secret store for the seed scripts rask's release renders,
Postgres and the object store for passwords from the secret store, the catalog for its database login. `make k3s-up`
wakes each when its turn has come (`scripts/wake_first_install.sh`): on a kind cluster that held the images, everything ran
after 120 seconds. Installed another way, by Argo CD or `helm install`, they look again by themselves, which takes several
minutes.

**The release's values are composed from git ([[XC-194]]).** `make k3s-up` upgrades with `--reset-values`, so the
release holds the chart's defaults and exactly what it supplies: `deploy/values-local.yaml`,
`deploy/values-e2e-suites.yaml` (what the live suites need), where the images come from
(`image.repository=$(K3S_REGISTRY)`, the dev registry `localhost:5000` by default), the image tags in
`deploy/values-live-pins.yaml`, and three
values it derives: `auth.oidc.issuer` (`DEV_ISSUER`), `vending.endpoint` (the store fixture's node port on the node's
address) and `auth.bootstrapAdmin` (the Dex fixture's alice, from `scripts/dex_principal.py`, as the live lanes derive
it). Nothing is read back from the live release, so a value that exists only there is dropped by the next upgrade, and
`make k3s-values` prints the composition (a server dry run) that `helm get values rask -o json` equals afterwards. The
values schema refuses a top-level key `values.yaml` does not declare, so a key the chart stopped reading fails the
render.

**Values written outside this repository are named, never copied in ([[XC-220]]).** What an install must carry for
something that is not the lakehouse (a sign-in client at the dev issuer, a bus user, a store reader, a declared grant)
lives in that thing's own repository and reaches the dev estate through four make variables, each a list of values files,
empty by default and appended after rask's own:

```bash
make k3s-up K3S_EXTRA_VALUES=<file for the rask release> K3S_DEX_EXTRA_VALUES=<file for the Dex fixture>
```

`K3S_OPENBAO_EXTRA_VALUES` does the same for the secret store fixture (a file that declares only `clients`) and
`K3S_OPERATOR_EXTRA_VALUES` for the operator's release (`make k3s-operator`). They are separate lists because the charts
take different keys, and the rask chart refuses a top-level key it does not
declare. With all of them empty, `make k3s-values` prints what it prints without them. A file that cannot be read is refused
before anything is installed. The values `make k3s-up` derives and passes with `--set` win over any file. A host that
always installs with the same files exports the variables in its own environment; run without them, the next
`make k3s-up` drops what the files added, as it drops any value git does not supply.

**A new build reaches the release by tag through the pins file.** A tag is the short id of the commit the image is built
from (`git rev-parse --short=9 HEAD`). Commit the change, name that commit in the pins file (which reads no cluster), build
from it, whatever is checked out, and upgrade. Then commit the pins: the estate's images are what git declares.

```bash
make k3s-pins TAGS="lance-rest-catalog=<commit> web-console=<commit>"
make k3s-build
make k3s-up
git commit deploy/values-live-pins.yaml
```

`make k3s-up` refuses a pins file that names no tag for `lance-rest-catalog` or
`web-console`, which would otherwise pull `:dev` and wait out `--wait`, and the values schema admits `image.tags` and
`image.digests` only for those two. `make k3s-pins` takes the builds by name only (it refuses a run with no `TAGS`: the
file is git's declaration, never a read of the cluster), and `make k3s-converge STEM=<stem> TAG=<tag>` sets one stem's
tag and upgrades past the split-stem check.

`k3s-build` (`scripts/k3s-build.sh`) covers the four images git pins in the dev registry: `lance-rest-catalog` (the
lakehouse image that serves catalog and maintenance) and `web-console` (the console's static-file image, from
`frontend.dockerfile`) at the tags in `deploy/values-live-pins.yaml`, `lance-operator` at the tag in
`deploy/operator/values-local.yaml`, and the NATS fixture's stand-in signer `bus-signer` at its `signer.image`. It passes
over a tag the registry holds, and refuses one that names no commit of the clone. `scripts/dagger-image.sh --name <stem>
--push 172.17.0.1:5000/<image>:<tag>` pushes a build of the checkout as it is. The release installs into
`RELEASE_NAMESPACE` (default `default`, the fixtures' namespace), and `deploy/values-live-pins.yaml` is committed: it is
the development estate's image declaration, so a reconciler re-applying git deploys the images the estate runs
([[XC-164]]). An estate on another host fills its own registry with `make k3s-build`.

The kind lane (`make e2e-ci`, `scripts/e2e_stack.sh`) has no registry: every image its render
side-loads (`scripts/side_loaded_images.py`) becomes an OCI tarball through `scripts/dagger-image.sh --tag … --out`, and
`kind load image-archive` loads it; nothing runs docker.

## Container images (`.docker/`)

Every image is built by Dagger (`.dagger/images.go`, reached through `scripts/dagger-image.sh`) from a dockerfile in
`.docker/`, with the repo root as context; the dockerfile is the single source of truth, so a build behaves the same
locally and in CI.

| Image | Dockerfile | Notes |
|---|---|---|
| `lance-rest-catalog` | `rest-catalog.dockerfile` | The lakehouse image, one image for several deployments: `catalog` and `maintenance`, plus the chart's Jobs and hooks. It installs no client, so deleting a client changes nothing it builds. |
| `web-console` | `frontend.dockerfile` | The console: the single-page app built to static files, served by its own small Bun server (`frontend/console/serve.ts`) with the runtime `config.json` the product chart mounts (`chart/templates/console.yaml`). No server-side rendering, no backend of its own; tini as PID 1, non-root `USER 10001`. |
| `lance-operator` | `operator.dockerfile` | The rask operator (ADR 0235), built from `operator/` alone and installed by its own chart, `operator/charts/rask-operator`. |

The console's topology (one route tree, its own shell on the `@ui-kit/core` design system, browser sign-in with PKCE) is documented in the
`rask-frontend` project skill (`.claude/skills/rask-frontend`).

## The engine is the user's

The lakehouse submits no job and runs no stage, training or engine
([ADR 0155](../adr/0155-the-medallion-is-tier-governance-in-the-catalog.md)): a pipeline is the user's, on the engine
they run, and it writes through the catalog's namespace doors. The chart installs no Ray (ADR 0153): no KubeRay
operator, no RayCluster or RayService, no GPU reservation and no Serve application.

A compute engine's companions (a Ray dashboard client, a Serve proxy, the engine's own fixtures) are clients outside
this repository (git history at `64ef118a9` holds them). The product chart names no part of an engine: no
address, token, scrape job, alert or network peer (ADR 0189).

## Helm chart (`chart/`)

`make k3s-up` runs `helm upgrade --install rask ./chart --wait --reset-values` with the values git declares. The chart deploys:

- **the lakehouse** — catalog and maintenance. No client is rendered here. The catalog runs as two Deployments of one image:
  `<release>-catalog`, and `<release>-catalog-rows`, to which it passes each request that reads or rewrites rows
  ([ADR 0239](../adr/0239-the-doors-that-read-or-rewrite-rows-run-in-pods-of-their-own.md)).
- **the console** (`templates/console.yaml`, `console.enabled`), the lakehouse's own UI
  ([ADR 0193](../adr/0193-the-inbox-is-retired-and-the-console-joins-the-product.md)): the Deployment and Service
  `rask-console` serving the `web-console` image on `console.port`, its ServiceAccount `rask-sa-console` with no token
  mounted (it calls no door), the ConfigMap `rask-console-config` holding the `/config.json` the browser boots from
  (the issuer `auth.oidc.issuer`, the client `console.oidc.clientId`, and `console.oidc.scopes` with the audience scope
  every governed door requires added by the chart, and `federated:id` with it under an `auth.oidc.connectors` map;
  `{"signIn": false}` with auth off),
  and the HTTPRoute `rask-console` sending `/` to it. Under `networkPolicy.enabled` its pod admits its port from
  anywhere and dials nothing.
- **The cluster route** (`templates/route.yaml`) — Gateway API HTTPRoutes on the platform's Gateway
  (`route.parentRefs`): `<release>-api` sends each door a service publishes (the catalog's `/v1` and `/management/v1`; never a probe) to
  its service with the path as it was sent, and the service strips its public prefix itself (the table is
  `rask.apiRoutes` in `_helpers.tpl`), and
  `<release>-dex`, rendered only with `auth.enabled` and `dex.enabled`, sends `/dex` to the development Dex. Both
  are longer prefixes than the console's `/`, so they keep winning. A real deployment names the hosts the
  routes answer (`route.hostnames`), and the render refuses one that names none, since a host-less route claims every
  host its listener accepts ([[XC-146]]). No rask process sits at the edge: an
  unmatched `/api/*` reaches the console's `/` route, whose `serve.ts` answers it 404 (the Gateway's own 404 with
  `console.enabled: false`), and every service authenticates each request itself. Only Core matches
  are used, so any conformant implementation serves them (kgateway, the intended production edge;
  Envoy Gateway, Istio, Cilium); in development it is k3s's Traefik with its Gateway provider switched on by
  `deploy/k3s/traefik-gateway.yaml`, which `scripts/k3s-install.sh` installs (GatewayClass `traefik`, Gateway
  `traefik-gateway` in kube-system, listener `web` on the node's port 80). The Gateway must allow request
  bodies of 256 MiB (`catalog.maxBodyBytes`); that is Gateway policy, not route (ADR 0165).
- **Optional, in-chart for development and the platform's in production** ([[XC-132]]): `openfga.enabled` (the
  OpenFGA subchart); see *Prerequisites in production*. The chart runs no Postgres: `postgres.*` names the one that
  holds the catalog's database and, while the chart runs OpenFGA, OpenFGA's.
- **Its own configuration of what it does not run**: the NATS stream
  Job (its streams and durable consumers), the ExternalSecrets and SecretStore, the object store's bucket and user hooks, and the dev OpenBao's seed scripts.

Everything else is a separate release ([[XC-085]], ADR 0153). `make k3s-up` installs the development set from
`deploy/fixtures` first (`make k3s-fixtures`): the External Secrets Operator, NATS, Postgres,
Dex, RustFS, OpenBao and the telemetry chain. It installs no client; a client's own
repository supplies its values to a lakehouse install with `-f`. A platform brings its own.

- **The console's sign-in client.** The Dex fixture declares the lakehouse's public client `rask-console` under its
  own `console` value (`deploy/fixtures/dex/chart/values.yaml`): PKCE, no secret, redirecting to `/auth/callback` on
  `:8080` and the Vite dev server's `:5173`, the dev server's origin allowed for CORS, and a trusted peer of the
  audience client. It is its own key, so a client's `clients` or `allowedOrigins` values cannot drop it by replacing a
  list. The fixture enforces S256 PKCE on every authorization code and serves no device grant; its own client
  `rask-web` is confidential, for the live lanes' password grant. A platform's issuer registers the same public client
  and names it in `console.oidc.clientId`.
- **A client's admissions** go through the seams the chart ships empty: `openbao.externalReaders` (an allowlist: a
  reader may hold only `nats-user-<app>` (not for a session user), `<app>-<name>` and `signing-public-<name>`, and the render refuses a lakehouse
  app id or any name another identity holds), `networkPolicy.objectStoreExtraFrom` and `nats.auth.users`. A client's
  roles on the catalog are grants to its ServiceAccount made at the catalog's access doors ([[LH-563]]), which no
  values file holds.
- **A client's store login is a published contract.** An `openbao.externalReaders` entry `<app>` gets the store role
  `<release>-<app>`: Kubernetes auth, bound to the entry's ServiceAccount, for a token of the audience
  `openbao.identity.audience`, under a policy that reads exactly the entry's secrets and may renew its token. A client
  whose pods run an agent of their own beside them (a sidecar and its control plane) ships that agent's objects and,
  under `networkPolicy.enabled`, the NetworkPolicy admitting its pods to its control plane: the product's default-deny
  selects every pod in the namespace and the product chart admits none to one.

### The first estate admin

`auth.bootstrapAdmin` names the first estate admin by principal, `<idp-id>~<user id>` (the idp id `auth.oidc.connectors`
gives their Dex connector; `dex~<userID>` for a development Dex user, LH-063), and the render refuses a bare name. The
chart renders it into the catalog's declaration, whose converge tick grants that principal `owner` on the estate's
own warehouse and `admin` on the estate root, the grants the estate-wide surfaces gate on, audits each tuple it writes
or revokes, and moves both when the value changes ([[XC-011]]); the declaration also names it admin of each declared
project that names none, the default project `default` included, which the catalog converges
([OPERATORS.md § 2](../OPERATORS.md)). Empty declares no
administrator, which a real deployment is refused at render (`prod-credentials.yaml`). `make k3s-up` names the Dex fixture's alice
(`DEV_ADMIN_EMAIL`), derived by `scripts/dex_principal.py` as the live lanes derive it.

### StorageClasses: omit, don't guess

No template names a StorageClass: a claim that omits `storageClassName` lets the **cluster's
default** class provision — the only portable answer (`local-path` is k3s's provisioner name and does not
exist on kind, whose default is `standard`). Note `storageClassName: ""` is *not* the same as omitting it:
the empty string disables dynamic provisioning, which is why the templates use `with`. No test pins it.

### Observability (`observability.enabled`)

The product chart renders **no OTel Collector** (ADR 0215). Each lakehouse service (catalog,
maintenance-worker) exports traces, metrics and logs over OTLP/HTTP to **`observability.export.endpoint`**, the
platform's OTLP gateway, as itself: every export carries the pod's projected ServiceAccount token for
`observability.identity.audience` (default `rask-otlp`) as a bearer, read from file on each request by the OTel SDK
credential entry point `rask_service_account` (`lakehouse.governed.otlp_identity`). No telemetry secret exists. The
governance trail rides the same export under the `lance.audit` instrumentation scope.

**The trail's records are counted as they are emitted, so a store can tell when it lost some.** The records ride the
log export, which is not lossless: a full export queue, a gateway that refuses an export or does not answer it, or a
process killed before its batch left each drop records. The SDK counts all but the last, and the alert `TelemetryLost`
reads those counters, but they do not say which records were lost, and a record is the only account of who granted a tuple
or was refused. Each service therefore also counts every record it emits on the metric export, as `audit.records`
(`audit_records_total` in a Prometheus-shaped store) by `action` and `outcome`. The trail is whole over a window when
the gateway admitted as many records to it as the services counted, and `audit.id` tells a record stored twice from two
events. The gateway therefore counts the audit records it
admits, as `audit.records.admitted` (`audit_records_admitted_total`): the development Collector does with its
`count/audit` connector, and a platform's gateway owes the same series. `deploy/alerting/rules.yml` pages on the
difference over an hour (`AuditRecordsNotReachingTheTrail`) and warns when the gateway counts nothing
(`AuditAdmissionsUncounted`). What the gateway admits and its store then loses is the gateway's own telemetry to
watch, and a process killed with a batch unsent loses that minute's count with its records.

**The gateway, store, dashboards and alerting are a prerequisite, not part of the chart** (ADR 0153). A platform
provides an **OTLP/HTTP gateway** that verifies ServiceAccount tokens of `observability.identity.audience` signed by the
cluster's issuer, routes the `lance.audit` scope to a store that refuses unauthenticated writes and deletes, and
admits that scope only from the lakehouse's own ServiceAccounts (`system:serviceaccount:<namespace>:<release>-sa-catalog`, `-sa-maintenance`), since any ServiceAccount of the cluster can ask for a token of the audience; it also
ships pod logs and scrapes OpenFGA as it sees fit. The install names the gateway in `observability.export.endpoint`
(values-prod leaves it empty and the render refuses that, and an http one on a real deployment, since every export
carries a bearer token), and the platform loads rask's alert rules, **`deploy/alerting/rules.yml`** (Prometheus rule-file format; proven by
`make alert-rules-check` and replayed against GreptimeDB by `make alert-rules-drill`), into its own
evaluator. The store must meet the audit store's contract in `chart/values.yaml` `observability`.

**Development** gets the chain from the `observability` fixture (`deploy/fixtures/observability`, release
`observability` in namespace `observability`, installed by `make k3s-up`), whose gateway `deploy/values-local.yaml` names:

| Component | Version | Service | Role |
|---|---|---|---|
| **OTel Collector** (the gateway) | contrib 0.157.0 | `otel-collector.observability:4318` (OTLP/HTTP), `:4317` (OTLP/gRPC) | Admits an export on 4318 only with a token of the audience from the cluster's issuer (oidc extension), routes `lance.audit` to GreptimeDB's `lance_audit`, tails pod logs, scrapes OpenFGA; 4317 takes OpenFGA's traces and feeds no log pipeline (`deploy/fixtures/observability/docs/collector.yaml.md`) |
| **GreptimeDB** | `greptimedb-standalone` 0.4.5 (app 1.1.1) | `greptimedb.observability:4000` | Metrics/logs/traces store on a local volume: OTLP at `/v1/otlp`, PromQL at `/v1/prometheus`, SQL at `/v1/sql`; a retention Job sets the database and audit-table TTLs |
| **Perses** | 0.22.0 | `perses.observability:8080` | rask's dashboards-as-code over GreptimeDB's PromQL |
| **vmalert** | v1.106.1 | `observability-vmalert:8880` | Evaluates `deploy/alerting/rules.yml` (passed with `--set-file`) |
| **Alertmanager** | v0.28.0 | `observability-alertmanager:9093` | Groups and holds firing alerts (no receiver: pages nowhere) |

**App instrumentation:** the chart launches each lakehouse service under `opentelemetry-instrument`
when telemetry is on, which wires the SDK, the logs and the HTTP clients. The app factory instruments the rest: each
request the cluster route hands the service is rooted or continued as one trace with its database statements in it, and
the process measures itself. Each turn of a background loop is a trace of its own, and a health read of a dependency is
in none and in no `http.client.*` figure. Which figure answers which question: [the operators'
guide](../OPERATORS.md#which-figure-answers-which-question). Every service exports plain OTLP/HTTP to the
gateway (`OTEL_EXPORTER_OTLP_ENDPOINT` when `observability.enabled=true`) and names
no store; the gateway adds whatever its store needs. When the toggle is off the env vars are absent and
instrumentation is a no-op. Standard OTLP throughout; OTel-Arrow is not used (the Python SDK lacks OTAP support).


Non-sensitive config comes from `values.yaml`, rendered into each Deployment's `env`; no credential is a chart value,
and every one reaches a pod from the secret store. See
`chart/README.md`.

## CI

- **`.github/workflows/ci.yml`** calls the Dagger module's functions (`lint`, `typecheck`, `openapi`, `test`,
  `charts`, `frontend`, `scan-*`) plus the kind-backed live jobs (`make e2e-ci`) and the console's Playwright suite;
  `dagger call <fn>` locally is the CI step.
- **`.github/workflows/docs.yml`** builds this Zensical site (`zensical build --clean`) and deploys it to GitHub
  Pages.
- **`.github/workflows/release.yml`** publishes a lakehouse release when the tag `lakehouse-vX.Y.Z` is pushed (§ Releases).

## Releases

A client repository pins the lakehouse by one version, `X.Y.Z`, the tag `lakehouse-vX.Y.Z` without its prefix
([[XC-187]]). Pushing the tag is the only way a release is made. The workflow first checks that CI passed on the tagged
commit's push to `main`, and publishes nothing if it did not; if CI was still running, run the workflow again once it is
green. It publishes to public GHCR with the job's own token, under `ghcr.io/<owner>`, the repository's owner as the
workflow reads it (`<registry>` below), signed as that repository's release workflow (`<owner>/<name>`):

| What | A client pins it as |
| --- | --- |
| The catalog image, amd64 and arm64 in one index | `<registry>/lance-rest-catalog@sha256:…` (the chart already names it) |
| The console image, amd64 and arm64 in one index | `<registry>/web-console@sha256:…` (the chart already names it) |
| The operator image, amd64 and arm64 in one index | `<registry>/lance-operator@sha256:…` (the operator chart already names it) |
| The product chart, pinned to the catalog's and the console's indexes' digests | `oci://<registry>/charts/rask`, `--version X.Y.Z` |
| The operator's resource definitions (ADR 0235), installed before the operator | `oci://<registry>/charts/rask-operator-crds`, `--version X.Y.Z` |
| The operator, pinned to its index's digest | `oci://<registry>/charts/rask-operator`, `--version X.Y.Z` |
| A lakehouse for its e2e | `dagger install github.com/<owner>/<name>@lakehouse-vX.Y.Z`, then `dag.Rask().Lakehouse("X.Y.Z", "oci://<registry>/charts/rask", "<owner>/<name>", …)` |

A new GHCR package is private until its visibility is set, and a job token cannot set it. So on the first release, the
org's package settings make each of the six packages public once: `lance-rest-catalog`, `web-console`, `lance-operator`,
`charts/rask`, `charts/rask-operator-crds` and `charts/rask-operator`.
Every later release publishes into them as they stand.

Each architecture's images are built natively on a runner of their own (`dagger call publish-image`): under emulation
the catalog image's import gate dies of SIGILL in a native wheel. Every image passes a scan gate before it is pushed: a
HIGH or CRITICAL finding a fixed release exists for refuses the release, and the job prints each image it pushed by
digest, which the workflow hands to the publish job as an artifact. `dagger call publish --pushed <file of those references>` then joins
exactly those images, one per image and platform, each bound to its repository and to the platform its own config names,
into one index per image, and refuses an index the registry then holds with any other child; it never resolves a
`<version>-<arch>` tag, so an image pushed over one after the scan is not what is signed ([[XC-215]]). It pushes the
product chart with `scripts/pin_chart_release.py`'s pin ([[XC-202]]), and the operator's two charts with the release's
version as their `version` and `appVersion`, the operator chart's `image` set to the operator index by digest and the
pinned render checked to name exactly that image. It signs each
index, every manifest in it and every chart keylessly, as the release workflow at the release's tag (a short-lived
Sigstore certificate for the workflow's OIDC token, recorded in the public transparency log, so no signing key exists),
attests each platform manifest's CycloneDX SBOM the same way, and verifies each signature and attestation as it is
made. A client checks one with `cosign verify --certificate-identity
https://github.com/<owner>/<name>/.github/workflows/release.yml@refs/tags/lakehouse-vX.Y.Z
--certificate-oidc-issuer https://token.actions.githubusercontent.com <image or chart>@<digest>`, and an SBOM with
`cosign verify-attestation --type cyclonedx` and the same two flags against a platform manifest. `dagger call
release-dry-run --version <semver>` runs the same path end to end into a registry that lives only in its session,
signing with a key pair generated there, and publishes nothing. `dagger call release-handoff` (an `ms-gates` leg) moves
every tag after its stand-in scan and proves the indexes and the verified charts (the product chart and the operator
chart) hold only the scanned images. The released chart is a real deployment by default, so it refuses the
development stand-ins until an install names the platform's services. `Lakehouse` is the exception: it stands the
release up as the local estate it is. It verifies the chart as signed by the release workflow at that version's tag, on the
digest the tag names, and fetches the archive by that digest ([[XC-216]]); verifies the catalog image the chart pins the
same way, and the operator's two charts and the operator image its chart pins the same way (it installs no operator),
copies the catalog image into a registry inside the session, installs that verified archive with the development fixtures
(`scripts/install_from_empty.sh`, `CHART`), and
returns a `RaskLakehouse` whose `Service` serves the catalog on 2333, Dex on 5556 and the object store on 9000. Bind that service as `rask-catalog`,
`rask-dex` and `rask-rustfs`, so a token's issuer and a vended endpoint resolve under the names the catalog uses.

A client integrates with it as its production release does ([[XC-189]]), with nothing done by hand:

- `values` is a values file with the chart values the client's release sets: `networkPolicy.objectStoreExtraFrom`. A
  key the stack sets with `--set` (`scripts/stack_values.sh`) stays the stack's, because Helm applies `--set` over every
  values file; `route.enabled` is one, since the session's cluster runs no Gateway.
- `dexClient`, `dexClientSecret` and `dexRedirectUris` register the client's own sign-in client with the Dex fixture
  (its `clients`), which the lakehouse's audience trusts, so a person signed in through it holds a token the doors take.
- `ServiceAccountToken(account, audience)` is the token the client's pod would project, for a client running outside
  the cluster: `account` is its `<namespace>:<name>`, and `audience` one door's, `rask-catalog` (the decision door
  included). The ServiceAccount is created as the client's own release would render it;
  an account the release or a fixture renders is refused, so a client cannot act as a lakehouse service.
- The client's roles are granted to its own identity at the catalog's access doors, signed in as the estate admin
  (alice@example.com), as its production deploy grants them ([[LH-563]]): `decider` on a project or a warehouse, a
  compaction job's `reader` and `maintainer` on what it compacts.

## State stores

- **The object store** (RustFS in development, the platform's S3 in production): every Lance table the catalog
  governs; the catalog keeps none of its governance records there, each being a row of its database (ADR 0230). Lance puts its commit CAS in the store, so no table's commit needs a database.
- **Postgres**: the catalog's database (`catalog`, schema `rask`: the principals, the events it owes the bus, the
  provenance of each announced commit (ADR 0231), and each record kind as ADR 0230 moves it) and OpenFGA's datastore,
  served by the `postgres` fixture (`rask-postgres`) in development and by the platform in production; the chart runs
  none (ADR 0228).
