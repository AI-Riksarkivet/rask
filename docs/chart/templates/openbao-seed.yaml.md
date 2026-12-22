# chart/templates/openbao-seed.yaml

## `{{- $signers := include "lance.signingKeys" (list .) | splitList " " | compact }}`

The scripts that fill the development secret store. The `openbao` fixture runs the server, and its pod runs these scripts
from this ConfigMap. The store keeps everything in memory, so a new pod starts empty.

The fixture mounts the scripts and Secrets at mode 0444. Do not use an `fsGroup` instead: it would also change the group
of the pod's ServiceAccount token, which the server could then not read, and its Kubernetes logins would fail.

## `mint.sh: |`

Makes a candidate key pair for each signing identity and copies `nsc` and `nk` for the seed. It always exits 0.

## `open-and-seed.sh: |`

The script writes to the server in its own pod. Through the Service it would reach the outgoing pod during a rollout, and
its writes would be lost with that pod. It keeps running, because a server that restarts in place comes back empty and must
be filled again. A rollout starts the new pod first, so that the new one can copy the signing pairs and the bus's trust
root from the old one.

A running pod picks up a changed script and runs it in place. A change that needs a new environment variable or mount must
therefore come under a new file name. Under the old name the running pod would run it, fail, and leave the Service before
its replacement has copied the keys.

## `set -e`

Call `seed` on its own, never as `seed || exit 1`. The shell ignores `-e` on the left of `||`, so a failed write would run
on to the readiness key.

## `open_store() {`

The server is not started with `server -dev`, which prints its root token and unseal key to the log. It starts empty, and
this function initializes and unseals it, creates the administrator token the fixture generated, and revokes the first
root token. Each step checks what is already done, so a restarted container can finish a run that was cut off.

A store that someone sealed after that is left sealed, and the script waits.

## `cd "$HOME"`

`nsc` reads its working directory, and this user cannot read the image's.

## `nsc() { "$NATS_TOOLS/nsc" -H "$B/nsc" "$@"; }`

The bus's trust root and users. A static user gets a stored credential. A session user, one with a ServiceAccount, gets
none: its pod presents its token, and the bus's signer signs a session with that user's scoped key.

## `revoke_undeclared() {`

A user's credential never expires, so a user that rask stops issuing must be revoked. The seed looks for stored users in
its own store and in the outgoing one, revokes those not in the table, and deletes their secrets. It stops if it cannot
list a store or if a secret does not name the key to revoke.

## `nats_user() {`

A user keeps its credential while its grants are unchanged, so a new seed disturbs no running client. When the grants
change, the same key gets a new credential and the old one is revoked. When the stored seed cannot be read, the user gets
a new pair and the old key is revoked.

## `revoke_older() {`

Revokes every credential issued before the oldest one still in use. That covers a key that left the table and that no
stored secret names any longer.

## `converge_auth() {`

The account of the bus's signer. It is kept while the present trust root issued it, so a new seed changes nothing the
server holds. The signer's keys go to `nats-callout`, which only the External Secrets Operator (ESO) reads.

## `drop_scopes() {`

Removes the key of a user that is no longer a session user. The server then closes that user's connections.

## `scope_user() {`

The bus holds a session to the scope of the key that signed it, so a changed row of `nats.auth.users` changes the scope and
keeps the key.

## `G=$DEV_CREDENTIALS`

Pass every generated value as `@file`, never as an argument or in output.

## `fingerprint() {`

A changed credential Secret is seeded again without replacing the pod. Replacing the pod without a surge would make new
signing pairs and a new bus trust root.

## `bao kv put secret/postgres password=@"$G/postgres-password" >/dev/null`

The store grants access by secret, so each secret holds only what all its readers may read.

## `bao kv put secret/{{ $.Values.postgres.catalog.issuer.secret }} password=@"$G/database-issuer-password" >/dev/null`

Read by ESO for the postgres fixture's provisioning Job alone.

## `bao kv put secret/object-store-root object-store-access-key={{ $.Values.objectStore.accessKey }} \`

RustFS signs every session with this root secret (GHSA-m77q-r63m-pj89), so whoever reads it can forge any session. Only
ESO's policy names it.

## `i="$HOME/seed/commit-id-key"`

The catalog derives each announcement's run id from this key. It is copied from the outgoing pod and never changed: under a
new key every commit not yet confirmed would be announced a second time.

## `for doc in "$STORE_IDENTITIES"/policy-*.json; do`

The roles and policies `secret-store-identities.yaml` renders.

## `roles_kept=" "; policies_kept=" default root "`

Deletes every role and policy that is not rendered, or an identity removed from the chart could still log in. Those a
client declares in the `openbao` fixture count as rendered.

## `bao secrets list -format=json | grep -q '"{{ $mount }}/"' || bao secrets enable -path={{ $mount }} database >/dev/null`

The store's database engine, which issues the credentials of the catalog's database. `verify_connection=false` lets this
write succeed before the postgres fixture has made the issuer.

## `converge_clients() {`

Runs the script the `openbao` fixture mounts for its `clients` (`docs/OPERATORS.md` § 10). A client's entry that fails is
logged and tried again each minute, and the store still becomes Ready.

## `bao kv put secret/openbao-seeded pod="$HOSTNAME" >/dev/null`

Must be the last write. The pod's readiness probe reads this key, so the Service sends readers only to a store that is
completely filled.
