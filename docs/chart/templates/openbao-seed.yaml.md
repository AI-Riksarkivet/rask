# chart/templates/openbao-seed.yaml

Rationale for `chart/templates/openbao-seed.yaml`. It lives here because Helm stores the chart's templates in
every release revision, under a 1 MiB ceiling. Each section is headed by the template line it explains.

## `{{- $signers := include "lance.signingIdentities" . | splitList " " | compact }}`

THE DEVELOPMENT STORE'S SEED, and only its seed. With `openbao.enabled` the server is the
`deploy/fixtures/openbao` release (in memory, DEMO ONLY), and rask renders the two scripts it runs as one ConfigMap,
`<release>-openbao-seed`, which the fixture names as `seedScripts`; the store's roles and policies are another,
`<release>-secret-store-identities` (secret-store-identities.yaml), which it names as `storeIdentities`. The fixture
pod runs `mint.sh` as an init container and `open-and-seed.sh` beside the server. What the seed writes, and who may read it, is
rask's to decide, because it is the list of rask's own secrets and readers (docs/architecture/deployment.md lists what
the platform's store must hold); how the server runs is the fixture's ([[XC-149]]).

The fixture mounts the scripts, the identities and both credential Secrets at 0444, not 0400 + an fsGroup: the seed (uid
65532) reads them, and an fsGroup would also make the pod's SA token 0640 root:<fsGroup>, which the server
cannot read once it drops to its own user, so its Kubernetes auth would review ESO's logins with ESO's own
token and refuse them (measured 2026-10-10, rev 293).

## `mint.sh: |`

MINT: a candidate pair per signing identity on a memory volume the server never mounts, and nsc and nk for
the seed's bus users (values.yaml `signing:`, `nats.auth`). Prints names only and always exits 0.

## `open-and-seed.sh: |`

THE POD SEEDS ITS OWN STORE. A seed that reaches the store through the Service writes to
whichever pod the Service routes to, and during a rollout that is the outgoing pod, whose
in-memory store is deleted with it. The script writes only to the server beside it, writes last the
key that server's readiness reads (`secret/openbao-seeded`), and stays running: a server restarted in
place comes back empty, and the loop at the end seeds it again with the same values. The fixture's
rolling update surges, so the outgoing pod serves until its replacement is seeded, and the replacement
carries the signing pairs and the bus trust root over from it through the Service.

ITS NAME IS PART OF ITS POD'S CONTRACT. A running seed executes a changed script again in place and leaves a script
that is gone alone (`[ -f "$0" ]` in the loop at the end), so a change the running pod can serve reaches it with no
rollout. A script that needs what the running pod lacks (an env var, a mount) takes a new name, as this one does for
`STORE_ROOT_TOKEN`, `STORE_KEYS` and `STORE_IDENTITIES`: under the old name the outgoing pod would run it, fail its
first check and leave the Service before its replacement had carried the signing pairs and the bus trust root from it.

## `set -e`

ERREXIT FOR THE WHOLE SCRIPT, never inside `seed`: POSIX ignores -e for every command of an
AND-OR list but the last, so `seed || exit 1` would run a failed write straight on to the
readiness key. Each check that may fail on purpose sits in an `if`, `until` or `&&`.

## `open_store() {`

THE SEED INITIALIZES ITS OWN SERVER ([[XC-165]], ADR 0169). The fixture's server is not `server -dev`, which prints its
root token and unseal key to its log (openbao 2.2.0 `command/server.go:2720,2732`), where anyone who can read logs, the
Collector's filelog included, would hold the store; it starts uninitialized and in memory, and logs only that a root
token was generated (measured 2026-10-18). `bao operator init` answers into the seed's memory volume (`STORE_KEYS`), the
seed unseals with the key on stdin, uses the init's root token to mint the store's administrator under the id the
fixture generates in-cluster (`STORE_ROOT_TOKEN`, a Secret mounted into this container alone; the JSON on stdin, so
the id is in no argument), revokes the init token, and mounts the KV v2 engine at `externalSecrets.kvMount`, which a
store outside dev mode starts without. Every step
re-checks what is already done, so a seed container that restarts part-way through finishes the same init; a server
that restarts comes back uninitialized and is initialized again under the same administrator, so a surge's new pod
still reads its outgoing one with it.

A SEALED STORE IS LEFT SEALED once its init has finished: a drill or an operator sealed it, and the seed waits for the
unseal (`tests/e2e-py/chaos.py`, which reads the key the seed keeps).

## `cd "$HOME"`

nsc reads its working directory, and the image's is not readable as this user (measured in nats-box 0.19.7).
The bao CLI reads its token from `$HOME/.vault-token`, which the seed links to the administrator token the fixture
mounts, so every `bao` in this container (the seed's, its readiness probe's, an operator's `kubectl exec`) is the
administrator and no token rides an env value or an argument. The fixture points HOME at its tmp emptyDir, and the
signing pairs the seed keeps there outlive a restart of either container.

## `{{- include "lance.signingShapes" . | nindent 4 }}`

ONE PAIR PER SIGNING IDENTITY, chosen from the kept copy, the store behind the Service, then the mint candidate
(values.yaml `signing:`). A value travels through shell variables, files and `@file` arguments, never argv or output.

## `nsc() { "$NATS_TOOLS/nsc" -H "$B/nsc" "$@"; }`

THE BUS TRUST ROOT AND ITS USERS (values.yaml `nats.auth`): the trust root and the route credential carried from the store
behind the Service or minted, then, under that root, every STATIC user of the table kept or issued (`nats_user`, below),
the AUTH account converged (`converge_auth`) and one scoped signing key per SESSION user (`drop_scopes`, `scope_user`), the
whole bundle kept before the first write. A session user (a row with a ServiceAccount) is issued no credential: its pod
presents its ServiceAccount token and the bus's signer signs a session with that user's scoped key, so the seed writes no
`nats-user-<user>` for it.

## `revoke_undeclared() {`

A STATIC BUS USER RASK STOPS ISSUING IS REVOKED, not just left unwritten. A user JWT the seed issues carries no expiry, and
the APP account that signed it stays trusted, so a credential the release does not issue would keep admitting
whoever holds it; not re-issuing it changes nothing at the broker. A user that is a session user falls under this too,
since the seed issues it no credential. Before it issues the table, the seed lists every
`nats-user-*` secret in this pod's store and in the store behind the Service (`store_list`), takes each name the
release's static users (`lance.natsStaticUsers`) do not hold, reads the user's public key out of the JWT that secret stores
(`jwt_key`: the `sub` of the payload), and adds it to the APP account's revocations (`nsc revocations add-user`). The
account JWT carrying the revocation is what `resolver_preload` holds, so it reaches the bus with the trust root. A
secret that holds no JWT naming a key fails the seed, since the seed cannot revoke what it cannot name; a store that
is unreachable or lists nothing counts as empty, and any other listing error fails the seed rather than seed without
knowing what rask does not issue.

After the bundle is written, each revoked user's secret is deleted from this pod's store (`bao kv metadata delete`),
so no reader is left a credential the bus refuses.

A REVOCATION REACHES THE RUNNING BUS AT ITS CONFIG RELOAD. Measured 2026-11-07 on nats-server 2.14.2 with nsc 2.15.0:
with the MEMORY resolver, a key revoked in a root that holds no users is refused once the account reaches
`resolver_preload` and the server reloads (SIGHUP, which the bus fixture's reloader sends when its auth Secret changes);
a client connected as that user is dropped at the reload, the other users keep connecting, and a restart keeps the
revocation.

## `nats_user() {`

A DECLARED STATIC USER KEEPS ITS KEY PAIR AND ITS JWT while its grants match. The seed reads the user's stored JWT and seed
from this pod's store, else from the store behind the Service; when the JWT was issued by the APP account and its
publish and subscribe grants equal the table's, both are kept as they are, so a reseed changes no credential a running
client holds. A changed grant is reissued under the SAME key, and the JWT it replaces is revoked `--at` that JWT's issue
time (`nsc revocations add-user -u <key> --at <iat>`), which refuses the old credential and admits the new one, issued at
least a second later. A user with no stored JWT gets a fresh pair from `nk`.

A stored JWT that names a key but whose seed is unreadable is HEALED, not refused: the user is issued a fresh pair and
the old key revoked `--at` the stored JWT's `iat` (at now when it names none), logged `NATS user <u>: replaced`, so the
store turns Ready again with no hand-run delete and the key nobody can prove possession of admits no one. The seed stops
only when the stored JWT names no key at all, since it could not revoke what it cannot name.

## `revoke_older() {`

THE ACCOUNT'S `*` REVOCATION SITS ONE SECOND BEFORE THE OLDEST JWT A STATIC USER HOLDS. Revoking `*` at a time refuses
every user JWT the APP account issued up to it, so this takes back every credential earlier reseeds left behind (a key
that left the table with no stored secret left to name it) while every credential
the table holds now is newer and keeps admitting. Written only when the bound moves.

Measured 2026-11-07 on nats-server 2.14.2, nsc 2.15.0 and nats.go 1.39.1: a client holding a revoked JWT is closed after
two refused reconnects, which is the closed connection a service's own connection opens again from (`lakehouse.events.bus`).

## `converge_auth() {`

THE SIGNER'S OWN ACCOUNT, `AUTH`, converged under the trust root and kept while it is what this root issued, so a reseed
changes nothing the server holds (measured 2026-11-15 on nsc 2.15.0 and nats-server 2.15.2): the user `callout`, which may
subscribe to `$SYS.REQ.USER.AUTH` and publish nothing but responses; a bearer user `sentinel` denied every subject, which
the server holds as its `default_sentinel` so a pod presents no NATS JWT, only its token; one account signing key, which
signs the signer's answers (`issuer_seed`); and the external authorization (`nsc edit authcallout`) naming `callout` as the
auth user and APP as the allowed account. The signer's user, its signing seed, the account public keys and each session
user's scoped seed are written as secret `nats-callout`, which only ESO reads, for the fixture's signer; the sentinel's JWT
goes to `nats-server` as `default_sentinel`.

## `drop_scopes() {`

ONE SCOPED SIGNING KEY PER SESSION USER IN APP, its role the user's name. A key whose role names no session user, or whose
seed this root does not hold, is removed from the account. Removing a key closes every connection whose user it signed
(nats-server 2.15.2 `accounts.go:4040-4056`, read, not run here), so a user that stops being a session user loses its
sessions at the next reload.

## `scope_user() {`

THE KEY'S SCOPE IS THE USER'S ROW. `scope_user <user> <publish> <subscribe>` keeps the user's key when its scope already
holds the row's lists, and otherwise re-scopes the SAME key (`nsc edit signing-key --role <user> --allow-pub --allow-sub`)
or adds one, so a changed row changes the permissions of every later session without a new key. The scope, not the signer's
code, is what the bus enforces: a session the signer signs with this key carries no permissions of its own. The key's seed is
kept in the trust root and written to `nats-callout` as `key-<user>`.

## `G=$DEV_CREDENTIALS`

EVERY GENERATED VALUE REACHES THE STORE AS `@file`, never argv, output or the render ([[XC-004]]):
the dev credentials from the ESO-generated Secret, and what is minted here from files written here. The two Dex values are the development IdP's own (deploy/fixtures/dex holds them, XC-025).

## `fingerprint() {`

THE MOUNTED CREDENTIALS ARE READ ON EVERY SEED, and a change to them is a reason to seed: kubelet
refreshes a mounted Secret in place, so rotating a credential's Secret (`<release>-dev-credential-<key>`) reaches the
store through the loop below without replacing the pod, whose
replacement without a surge would re-mint the signing pairs and the NATS root (OPERATORS.md 6-8).

## `bao kv put secret/postgres password=@"$G/postgres-password" >/dev/null`

ONE SECRET PER READER SET ([[XC-165]]): the store grants by secret name, so a field of a shared bundle is read
by everyone who may read the bundle. Each secret here has exactly the readers `lance.storeReads` and `lance.esoReads`
give it, and two readers of one value read one secret, never a copy.

## `bao kv put secret/{{ $.Values.postgres.catalog.issuer.secret }} password=@"$G/database-issuer-password" >/dev/null`

The issuer's password, the one database password ([[LH-614]]), at the store name `postgres.catalog.issuer.secret`
(field `password`), from the dev credential generated for it, and only while the estate uses the development Postgres.
ESO reads it for the postgres fixture's provisioning Job alone, which sets the issuer's password from it; no rask pod
reads it. A platform's store holds none: its operator gives the engine's connection the issuer's password directly.

## `bao kv put secret/object-store-root object-store-access-key={{ $.Values.objectStore.accessKey }} \`

THE DEVELOPMENT STORE'S ROOT PAIR, at a path of its own and only with `objectStore.enabled`. On RustFS the root
secret signs every STS session token the store issues (GHSA-m77q-r63m-pj89, intentionally unfixed), so whoever reads it
can forge any credential the catalog vends (ADR 0168). No service reads it: no role's policy but ESO's grants it, and
ESO writes it into `<release>-object-store-root` for the store and the provisioning hook alone. Both halves sit in one
object, as the store's non-optional secret volume needs them. No other secret here holds an object-store key: every
lakehouse workload's store identity is its ServiceAccount token ([[XC-084]], ADR 0170).
`tests/chart/test_every_secret_in_the_dev_store_has_exactly_its_readers.py` follows it through every path a pod reads a
secret by.

## `i="$HOME/seed/commit-id-key"`

LH-497: the key the catalog derives every announcement's run id under, which only the catalog reads (`lance.storeReads`). Carried from the store behind the Service when a pod replaces this one, like a signing pair, because it is never rotated: an id derived under a new key would announce every commit still unconfirmed a second time. Minted as 32 random bytes of hex only when no store serves one. A platform store's operator provisions `commit-id-key` itself; the catalog is not Ready until it reads one.

## `bao auth enable -path={{ $.Values.externalSecrets.kubernetesAuthPath }} kubernetes 2>/dev/null || echo "kub...`

THE STORE'S KUBERNETES AUTH, which every identity that reads it logs in through: ESO's SecretStore, as the role
`{{ $.Values.externalSecrets.role }}` bound to ESO's ServiceAccount, and each app, as the role
`<release>-<app id>` bound to that app's ServiceAccount and to the audience its pod's projected token carries
([[XC-165]]). Measured 2026-09-08: the operator ran 3/3 with ZERO SecretStores in the cluster while nothing enabled that
auth backend or created that role, so every ExternalSecret sat in SecretSyncedError, which reads as a broken deploy
rather than a missing prerequisite.

IT BELONGS IN THE SEED because this is the one place that already holds the store's administrator token and already
writes the paths the roles must be allowed to read; a separate bootstrap would need a second copy of both. The server
reviews each login's token against the API server with its own, through `system:auth-delegator` (the fixture's
ServiceAccount).

## `for doc in "$STORE_IDENTITIES"/policy-*.json; do`

EVERY ROLE AND POLICY IS A DOCUMENT rask renders for any store (secret-store-identities.yaml, mounted at
`STORE_IDENTITIES`), applied as it is: the render gate reads the same documents to decide who can read each secret, and
a platform store's operator creates the same roles and policies from them.

EVERY STEP IS IDEMPOTENT: `auth enable` on an existing mount is the only one that errors, and it is the expected
outcome on re-run; a policy or a role written again replaces the one the store holds, so a changed document reaches
the store on the next seed (the loop below re-runs the seed when any rendered file changes).

## `roles_kept=" "; policies_kept=" default root "`

A ROLE OR POLICY RASK STOPS RENDERING IS DELETED. Writing the rendered documents replaces what they name and touches
nothing else, so an identity the release no longer has (a component removed, a client's `openbao.externalReaders`
entry dropped) would keep logging in and reading. After the writes the seed lists the store's Kubernetes-auth roles and
its policies and deletes every one no rendered `role-*.json` or `policy-*.json` names, keeping the store's built-in
`default` and `root` policies. The store is the development one, whose only writer of roles and policies is this seed,
so everything it holds outside the documents is what git stopped declaring. A role or policy a client declares in the
store's fixture (`client.<id>.<name>`, rendered into the documents at `STORE_CLIENTS`) counts as rendered here, so it is
kept while the fixture renders it; once its entry stops rendering, this prune deletes it before the fixture's converge
(`converge_clients` below) runs, which then has nothing of it left to remove.

## `bao secrets list -format=json | grep -q '"{{ $mount }}/"' || bao secrets enable -path={{ $mount }} database >/dev/null`

THE STORE'S DATABASE ENGINE ([[LH-614]], ADR 0230 §8), configured while the estate uses the development Postgres: the
engine at `postgres.catalog.credentials.mount`, enabled where absent, and its one connection, `<mount>/config/<release>-catalog`
(`lance.databaseEngineRole`), to the catalog's database as the issuer (`postgres.catalog.roles.issuer`). Its password
is the generated dev credential's file (`password=@`), so it reaches no argument list or output; OpenBao's own
`{{username}}`/`{{password}}` in `connection_url` stay literal for the plugin to fill. `allowed_roles` names the engine
roles the release renders, `password_authentication=scram-sha-256` hashes each credential's password before it reaches
Postgres, and `verify_connection=false` lets the write land before the fixture's provisioning Job has made the issuer
(the server, the Job and this seed start in any order; the first issue connects). Its `sslmode` is
`lance.postgresSslMode`, as OpenFGA's DSN is: `disable` for the development server, which serves no TLS inside the
namespace, and `verify-full` for a platform's, against the store's image's trust store.

## `for doc in "$STORE_IDENTITIES"/database-role-*.json; do`

EACH ENGINE ROLE IS A RENDERED DOCUMENT: `database-role-<engine role>.json` of `<release>-secret-store-identities`
(`lance.databaseCredentials`), the creation and revocation statements of the chart's `files/database-credential.json`
with the consumer's base role filled in, `db_name`, and `default_ttl` = `max_ttl` = `postgres.catalog.credentials.ttlSeconds`.
A platform store's operator writes the same documents. As with the store roles, an engine role the release no longer
renders is deleted after the writes, so a consumer git stopped declaring gets no credential issued.

## `converge_clients() {`

A CLIENT'S OWN OBJECTS ARE THE STORE FIXTURE'S, converged after the estate's (XC-230, docs/OPERATORS.md § 10). The
`openbao` fixture renders each `clients.<id>` entry of its values into documents beside its converge script (ConfigMap
`rask-openbao-clients`, mounted at `STORE_CLIENTS`), and the seed runs that script with the administrator token: the
lakehouse's chart names no client, and only calls what the store mounts. The script is given the Kubernetes auth mount
and the Service's address, from which it carries a connection's issuer password out of the outgoing pod during a
rollout. A client's entry that fails to converge (its connection URL unreachable, a key's type changed) does not fail
the seed: the store is still the lakehouse's and goes Ready, the failure is logged, and the converge is tried again every
twelfth five-second tick until it succeeds. Within the converge one client's failure is that client's: the others are
converged, and the script ends non-zero so the retry comes. The documents are part of `rendered()`, so a changed entry re-runs the seed in
place.

## `bao kv put secret/openbao-seeded pod="$HOSTNAME" >/dev/null`

READY ONCE SEEDED: the seed container's readiness probe reads this key with the administrator token, so the Service
routes a reader only to a store holding the whole seed, and a server restarted in place leaves the endpoints until it
is seeded again. The server's own probe reads `sys/health`, which needs no token.
