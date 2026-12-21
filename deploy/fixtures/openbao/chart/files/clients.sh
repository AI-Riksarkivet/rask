# shellcheck shell=sh
# Converges this store onto the clients the fixture's values declare (`clients`), from the documents its template renders
# beside this script: for each client, its Kubernetes auth roles and policies (`client.<id>.<name>`), a database engine
# at clients/<id>/database with one connection per declared database and its roles, the issuer's password in the client's
# own kv at clients/<id>/kv/<connection>-issuer, and a transit engine at clients/<id>/transit with its keys and their
# rotation. A connection declared with a CA names the copy ESO keeps in STORE_CLIENT_CAS as its `sslrootcert`, which the
# store's server reads on each connection it opens; a static role rotates the password of a login the client's Postgres
# already holds. What the documents no longer name is removed: a mount is disabled, which revokes every lease it issued, a
# database role's leases are revoked before the role is deleted, and a policy, connection, static role or key is deleted
# (the login a static role rotated is the client's, and stays). A client whose objects cannot be converged (a mount whose
# leases cannot be revoked, a transit key declared with another type, a CA not yet copied, a static role whose login the
# issuer cannot reach) is reported and left as it is, the others are converged, and the script exits non-zero so the
# seed tries again. rask's seed runs it after its own identities, with the store's administrator token.
#
# STORE_CLIENTS        the directory of documents
# STORE_CLIENT_CAS     the directory of the clients' database CAs, the same path the store's server reads them at
# STORE_KUBERNETES_AUTH the Kubernetes auth mount the roles are written under
# STORE_SERVICE_ADDR   the store behind the Service, read for an issuer password the outgoing pod holds (optional)
set -eu
# shellcheck disable=SC3040 # the sh this runs under, busybox, openbao/openbao:2.2.0's, takes it and fails a failed producer's pipe (measured 2026-12-21)
set -o pipefail
DOCS=${STORE_CLIENTS:?the directory of the clients documents}
AUTH=${STORE_KUBERNETES_AUTH:?the Kubernetes auth mount}
KEPT="$HOME/seed/clients"
mkdir -p "$KEPT"
failed=0
# A client whose objects did not converge: said once, and the script ends non-zero after converging the rest.
unconverged() { echo "$1" >&2; failed=1; }

# A listing's names, one per line: `bao list -format=json` prints a JSON array, and `{}` (exit 2) when nothing is there.
names_of() { printf '%s\n' "$1" | tr -d ' ",[]{}' | sed '/^$/d'; }
bao_list() {
  if out=$(bao list -format=json "$1" 2>&1); then names_of "$out"; return 0; fi
  case "$out" in
    "{}"|*"No value found at"*|*"no handler for route"*) return 0 ;;
  esac
  echo "cannot list $1, refusing to converge without knowing what the clients no longer declare: $out" >&2
  exit 1
}
# The documents named <prefix><name>.json, as <name> per line.
declared() {
  for f in "$DOCS"/"$1"*.json; do
    [ -e "$f" ] || continue
    n=${f##*/"$1"}
    printf '%s\n' "${n%.json}"
  done
}
# Read from a here-document, not a pipe: under pipefail a producer that `grep -q` stops reading early fails the pipe.
has() {
  grep -qxF -- "$1" <<EOF
$2
EOF
}

wanted_mounts() {
  for n in $(declared database-config-); do printf 'clients/%s/database/\nclients/%s/kv/\n' "${n%%.*}" "${n%%.*}"; done
  for n in $(declared transit-key-); do printf 'clients/%s/transit/\n' "${n%%.*}"; done
}
wanted=$(wanted_mounts | sort -u)
all=$(bao secrets list -format=json)
mounted=$(printf '%s\n' "$all" | grep -o '"clients/[^"]*/"' | tr -d '"' | sort -u || true)
for m in $mounted; do
  has "$m" "$wanted" && continue
  if bao secrets disable "$m" >/dev/null; then echo "disabled $m, which no client declares: its leases are revoked"
  else unconverged "cannot disable $m, which no client declares (its leases are not all revoked): kept, and tried again"; fi
done
for m in $wanted; do
  has "$m" "$mounted" && continue
  case "$m" in
    */database/) bao secrets enable -path="$m" database >/dev/null ;;
    */kv/) bao secrets enable -path="$m" -version=2 kv >/dev/null ;;
    */transit/) bao secrets enable -path="$m" transit >/dev/null ;;
  esac
  echo "enabled $m"
done

# The issuer's password: kept in this pod, else in this store, else carried from the store behind the Service (the
# outgoing pod's, during a rollout), else generated. The client's own Postgres is provisioned with it, read from the
# client's kv by the client's own role, so it is generated once and never again while any store holds it.
carried() {
  [ -n "${STORE_SERVICE_ADDR:-}" ] || return 3
  if got=$(BAO_ADDR=$STORE_SERVICE_ADDR BAO_CLIENT_TIMEOUT=5s bao kv get -field=password "$1" 2>&1); then return 0; fi
  case "$got" in
    "No value found at"*|*"connect: connection refused"*|*"preflight capability check returned 403"*) return 3 ;;
  esac
  echo "cannot read $1 behind the Service, refusing to give the connection another password: $got" >&2
  exit 1
}
issuer_password() {
  p="$KEPT/$1.$2"
  [ -s "$p" ] && return 0
  if got=$(bao kv get -field=password "clients/$1/kv/$2-issuer" 2>&1); then how=kept
  elif case "$got" in "No value found at"*) false ;; *) true ;; esac; then
    echo "cannot read clients/$1/kv/$2-issuer in this store, refusing to give the connection another password: $got" >&2; exit 1
  elif carried "clients/$1/kv/$2-issuer"; then how=carried
  else got=$(head -c 24 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n'); how=generated
  fi
  (umask 077; printf '%s' "$got" > "$p.new")
  mv "$p.new" "$p"
  echo "issuer password of $1/$2: $how"
}

for n in $(declared database-config-); do
  id=${n%%.*}; c=${n#*.}
  issuer_password "$id" "$c"
  bao kv put "clients/$id/kv/$c-issuer" password=@"$KEPT/$id.$c" >/dev/null
  bao write "clients/$id/database/config/$c" @"$DOCS/database-config-$n.json" password=@"$KEPT/$id.$c" >/dev/null
  # Written even before its CA arrives: until then the engine cannot verify the server, so it issues nothing.
  if [ -e "$DOCS/database-ca-$n.json" ]; then
    ca="${STORE_CLIENT_CAS:?the directory of the CAs of the clients}/$n.pem"
    if grep -q -- 'PRIVATE KEY' "$ca" 2>/dev/null; then
      unconverged "the CA of the connection $c of $id holds a private key ($(cat "$DOCS/database-ca-$n.json")): name the key of the Secret that holds the certificate alone"
    elif ! grep -q -- '-----BEGIN CERTIFICATE-----' "$ca" 2>/dev/null; then
      unconverged "the CA of the connection $c of $id has not reached the store ($(cat "$DOCS/database-ca-$n.json")): ESO copies it once the client grants the read, and the engine issues nothing for $c until then"
    fi
  fi
done
# Roles and static roles share one namespace in a connection's engine (2.2.0: "Role and Static Role names must be
# unique"), so the ones no longer declared go before any is written: a role a client moves from leased to static, or
# back, is written on the same pass.
for m in $(printf '%s\n' "$wanted" | grep '/database/$' || true); do
  id=${m#clients/}; id=${id%%/*}
  roles=$(declared database-role- | sed -n "s/^$id\.//p")
  listed=$(bao_list "${m}roles")
  for r in $listed; do
    has "$r" "$roles" && continue
    # A deleted role's issued logins would otherwise live out their leases, so they are revoked first, and waited for.
    if bao lease revoke -sync -prefix "${m}creds/$r" >/dev/null; then
      bao delete "${m}roles/$r" >/dev/null; echo "deleted the database role $r of $id and revoked its logins, which it no longer declares"
    else unconverged "cannot revoke the logins of the database role $r of $id, which it no longer declares: kept, and tried again"; fi
  done
  static=$(declared database-static-role- | sed -n "s/^$id\.//p")
  listed=$(bao_list "${m}static-roles")
  for r in $listed; do
    has "$r" "$static" && continue
    bao delete "${m}static-roles/$r" >/dev/null; echo "deleted the static role $r of $id, which it no longer declares; its login is the client's and stays"
  done
done
for n in $(declared database-role-); do
  id=${n%%.*}; r=${n#*.}
  bao write "clients/$id/database/roles/$r" @"$DOCS/database-role-$n.json" >/dev/null
done
# Writing a static role sets its login's password at once, through the issuer, so it needs the client's Postgres up and
# the login granted to the issuer; writing it again keeps the password (measured on 2.2.0).
for n in $(declared database-static-role-); do
  id=${n%%.*}; r=${n#*.}
  # A static role's login cannot change in place (2.2.0: "cannot update static account username"), so a role declared
  # with another login is deleted first; the login it rotated stays the client's.
  want=$(sed -n 's/.*"username":"\([^"]*\)".*/\1/p' "$DOCS/database-static-role-$n.json")
  if have=$(bao read -field=username "clients/$id/database/static-roles/$r" 2>/dev/null) && [ "$have" != "$want" ]; then
    bao delete "clients/$id/database/static-roles/$r" >/dev/null; echo "deleted the static role $r of $id, declared again with another login"
  fi
  if ! bao write "clients/$id/database/static-roles/$r" @"$DOCS/database-static-role-$n.json" >/dev/null; then
    unconverged "cannot write the static role $r of $id: its login must exist and its issuer administer it; tried again"
  fi
done
for m in $(printf '%s\n' "$wanted" | grep '/database/$' || true); do
  id=${m#clients/}; id=${id%%/*}
  connections=$(declared database-config- | sed -n "s/^$id\.//p")
  listed=$(bao_list "${m}config")
  for c in $listed; do
    has "$c" "$connections" && continue
    bao delete "${m}config/$c" >/dev/null; echo "deleted the database connection $c of $id, which it no longer declares"
  done
  listed=$(bao_list "clients/$id/kv/metadata")
  for s in $listed; do
    has "${s%-issuer}" "$connections" && continue
    bao kv metadata delete "clients/$id/kv/$s" >/dev/null; echo "deleted clients/$id/kv/$s, which no connection of $id names"
  done
done

connections=$(declared database-config-)
for p in "$KEPT"/*; do
  [ -e "$p" ] || continue
  has "${p##*/}" "$connections" || rm -f "$p"
done

for n in $(declared transit-key-); do
  id=${n%%.*}; k=${n#*.}
  want=$(sed -n 's/.*"type":"\([a-z0-9-]*\)".*/\1/p' "$DOCS/transit-key-$n.json")
  if have=$(bao read -field=type "clients/$id/transit/keys/$k" 2>/dev/null); then
    if [ "$have" != "$want" ]; then
      unconverged "transit key $k of $id is $have and declared $want: a key's type cannot change, so remove its entry, seed, and declare it again"
      continue
    fi
  else
    bao write "clients/$id/transit/keys/$k" type="$want" >/dev/null; echo "transit key $k of $id: created"
  fi
  # Every pass, so a rotation or floor the entry stops declaring returns to the default (none, and version 1).
  if ! bao write "clients/$id/transit/keys/$k/config" @"$DOCS/transit-config-$n.json" >/dev/null; then
    unconverged "cannot set the rotation of transit key $k of $id (a floor above its latest version is refused): kept as it was, and tried again"
  fi
done
for m in $(printf '%s\n' "$wanted" | grep '/transit/$' || true); do
  id=${m#clients/}; id=${id%%/*}
  keys=$(declared transit-key- | sed -n "s/^$id\.//p")
  listed=$(bao_list "${m}keys")
  for k in $listed; do
    has "$k" "$keys" && continue
    bao write "${m}keys/$k/config" deletion_allowed=true >/dev/null
    bao delete "${m}keys/$k" >/dev/null; echo "deleted the transit key $k of $id, which it no longer declares"
  done
done

for n in $(declared policy-client.); do bao policy write "client.$n" "$DOCS/policy-client.$n.json" >/dev/null; done
for n in $(declared role-client.); do bao write "auth/$AUTH/role/client.$n" @"$DOCS/role-client.$n.json" >/dev/null; done
policies=$(declared policy-client.)
roles=$(declared role-client.)
listed=$(bao_list "auth/$AUTH/role")
for r in $(printf '%s\n' "$listed" | sed -n 's/^client\.//p'); do
  has "$r" "$roles" && continue
  bao delete "auth/$AUTH/role/client.$r" >/dev/null; echo "deleted the store role client.$r, which no client declares"
done
listed=$(bao policy list -format=json)
for p in $(names_of "$listed" | sed -n 's/^client\.//p'); do
  has "$p" "$policies" && continue
  bao policy delete "client.$p" >/dev/null; echo "deleted the store policy client.$p, which no client declares"
done
echo "converged $(declared client- | wc -l | tr -d ' ') clients: $(printf '%s\n' "$roles" | sed '/^$/d' | wc -l | tr -d ' ') roles, $(printf '%s\n' "$policies" | sed '/^$/d' | wc -l | tr -d ' ') policies"
exit "$failed"
