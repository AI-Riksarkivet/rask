#!/usr/bin/env bash
# Run the e2e suites against a deployed release. It installs nothing: every address and credential is read off the
# release. scripts/e2e_stack.sh runs them on a cluster it installs.
#
# Usage:  bash scripts/e2e_live.sh [-m MARKER | FILE...]
#         RELEASE=rask KUBECONFIG=$HOME/.kube/k3s.yaml bash scripts/e2e_live.sh -m cas
#
# Phase 1's acceptance with its drills, which take the release's dependencies down, then the soak five minutes later:
#         bash scripts/e2e_live.sh -m phase1 --require-live --chaos --keep-drive PATH
#         bash scripts/e2e_live.sh -m soak --require-live --soak PATH
set -euo pipefail

RELEASE="${RELEASE:-rask}"
export KUBECONFIG="${KUBECONFIG:-$HOME/.kube/k3s.yaml}"
BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.localbin"
export PATH="$BIN:$PATH"

step() { printf '\n\033[1m>> %s\033[0m\n' "$*"; }
fail() { printf '\033[31m!! %s\033[0m\n' "$*" >&2; exit 1; }

command -v kubectl >/dev/null || fail "kubectl is not on PATH"
kubectl get ns >/dev/null 2>&1 || fail "no reachable cluster (KUBECONFIG=$KUBECONFIG)"

. "$(dirname "${BASH_SOURCE[0]}")/e2e_credentials.sh"
trap 'rm -rf "$CREDENTIALS"' EXIT

# svc <name> [namespace]: the Service's `<ClusterIP>:<port>`, which a k3s host can reach. The port named `http` comes
# first, because OpenFGA lists its gRPC port before it.
svc() {
  local name="$1" ip port
  local ns=()
  [ -n "${2:-}" ] && ns=(--namespace "$2")
  ip="$(kubectl get svc "$name" "${ns[@]}" -o jsonpath='{.spec.clusterIP}' 2>/dev/null || true)"
  port="$(kubectl get svc "$name" "${ns[@]}" -o jsonpath='{.spec.ports[?(@.name=="http")].port}' 2>/dev/null || true)"
  [ -n "$port" ] || port="$(kubectl get svc "$name" "${ns[@]}" -o jsonpath='{.spec.ports[0].port}' 2>/dev/null || true)"
  [ -n "$ip" ] && [ -n "$port" ] && printf '%s:%s' "$ip" "$port"
}

step "1/4 discovering the deployed release"
CATALOG="$(svc "$RELEASE-catalog")"  || true
# The edge is k3s's Gateway, Traefik's Service.
EDGE="$(svc traefik kube-system)"   || true
S3="$(svc "$RELEASE-rustfs")"        || true
DEX="$(svc "$RELEASE-dex")"          || true
FGA="$(svc "$RELEASE-openfga")"      || true
GREPTIME="$(svc greptimedb observability)" || true
# The bus the catalog dials. One that is no Service in this cluster resolves to nothing.
NATS_HOST="$(kubectl get deployment "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[*].env[?(@.name=="RASK_BUS_URL")].value}' 2>/dev/null | sed -E 's#^(nats|tls)://([^:/.,]+).*#\1 \2#' || true)"
NATS=""
NATS_SCHEME="${NATS_HOST%% *}"
NATS_HOST="${NATS_HOST##* }"
[ -n "$NATS_HOST" ] && NATS="$(svc "$NATS_HOST")" || true
[ -n "$CATALOG" ] || fail "no $RELEASE-catalog service — is the release deployed?"
printf '   catalog=%s edge=%s s3=%s\n' "$CATALOG" "$EDGE" "$S3"

step "2/4 minting a real bearer through Dex"
DEX_CLIENT="$(kubectl get cm "$RELEASE-dex" -o jsonpath='{.data.config\.yaml}' 2>/dev/null | sed -n 's/^ *- id: *//p' | head -1)"
DEX_SECRET="$(kubectl get cm "$RELEASE-dex" -o jsonpath='{.data.config\.yaml}' 2>/dev/null | sed -n 's/^ *secret: *//p' | head -1)"
: "${DEX_CLIENT:=rask-web}" ; : "${DEX_SECRET:=lance-catalog-secret}"
# The catalog refuses a token without this audience. Dex adds it only for a client the audience's own client trusts, asked
# for with the cross-client scope `mint` names.
OIDC_AUDIENCE="$(kubectl get deploy "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="RASK_OIDC_AUDIENCE")].value}' 2>/dev/null)"
: "${OIDC_AUDIENCE:=rask-lakehouse}"
mint() { password_grant "http://$DEX/dex/token" "$DEX_CLIENT" "$DEX_SECRET" "openid email federated:id audience:server:client_id:$OIDC_AUDIENCE" "$1" password; }
ALICE="$(mint alice@example.com)"
[ -n "$ALICE" ] || fail "Dex issued no token for alice — is auth enabled and dex reachable at $DEX?"
printf '   alice=%s…\n' "${ALICE:0:18}"

step "3/4 reading the estate's own secrets"
# The suites reach the store as an identity of their own, never with its root key pair.
. "$(dirname "$0")/suites_store_token.sh"
minted="$(suites_store_token "$RELEASE")" || fail "could not mint a store token for rask-e2e-suites (is deploy/values-e2e-suites.yaml in the release?)"
keep store-token "$minted"
keep token "$ALICE"
keep dex-secret "$DEX_SECRET"

# url VARNAME HOST [PATH]: export VARNAME=http://HOST PATH only if HOST resolved. A suite skips on an unset address, but
# fails inside a client library on a bare `http://`.
_missing=""
url() {
  local var="$1" host="$2" suffix="${3-}"
  if [ -n "$host" ]; then export "$var=http://$host$suffix"; else _missing="$_missing $var"; fi
}
url LANCE_E2E_CATALOG_URL     "$CATALOG"
url RASK_E2E_EDGE_URL         "$EDGE"
url LANCE_E2E_S3              "$S3"
url LANCE_E2E_S3_ENDPOINT     "$S3"
url LANCE_E2E_DEX             "$DEX" /dex
url LANCE_E2E_FGA             "$FGA"
url LANCE_E2E_GREPTIME_URL    "$GREPTIME"
# A bus in operator mode (`tls://`) admits only a session its signer grants, so the suites present a ServiceAccount token
# as the user deploy/values-e2e-suites.yaml declares for them.
if [ -n "$NATS" ] && [ "$NATS_SCHEME" = "tls" ]; then
  PERMISSIONS="$(kubectl get configmap "$RELEASE-nats-permissions" -o jsonpath='{.data.permissions\.json}' 2>/dev/null || true)"
  BUS_AUDIENCE="$(jq -r '.audience // empty' <<<"$PERMISSIONS" 2>/dev/null || true)"
  BUS_ACCOUNT="$(jq -r '.users["e2e-suites"].serviceAccount // empty' <<<"$PERMISSIONS" 2>/dev/null || true)"
  BUS_CA="$(kubectl get deployment "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.volumes[?(@.name=="bus-ca")].configMap.name}' 2>/dev/null || true)"
  if [ -n "$BUS_AUDIENCE" ] && [ -n "$BUS_ACCOUNT" ] && [ -n "$BUS_CA" ]; then
    minted="$(kubectl create token "${BUS_ACCOUNT##*:}" --audience "$BUS_AUDIENCE" --duration 2h)" \
      || fail "could not mint a $BUS_AUDIENCE token for ${BUS_ACCOUNT##*:}"
    keep bus-token "$minted"
    keep bus-ca.crt "$(kubectl get configmap "$BUS_CA" -o jsonpath='{.data.ca\.crt}')"
    export LANCE_E2E_NATS_URL="tls://$NATS" LANCE_E2E_NATS_USER=e2e-suites LANCE_E2E_NATS_TLS_NAME="$NATS_HOST"
    export LANCE_E2E_NATS_TOKEN_FILE="$CREDENTIALS/bus-token" LANCE_E2E_NATS_CA_FILE="$CREDENTIALS/bus-ca.crt"
  else
    _missing="$_missing LANCE_E2E_NATS_URL(no-e2e-suites-session-user)"
  fi
elif [ -n "$NATS" ]; then export LANCE_E2E_NATS_URL="nats://$NATS"; else _missing="$_missing LANCE_E2E_NATS_URL"; fi
[ -z "$_missing" ] || printf '   NOT DISCOVERED (their suites will skip, which fails the run):%s\n' "$_missing"
if [ -n "$FGA" ]; then
  # OpenFGA admits only a `rask-openfga` token of two ServiceAccounts, of which this is one.
  minted="$(kubectl create token "$RELEASE-sa-hooks" --audience rask-openfga --duration 2h)" \
    || fail "could not mint a rask-openfga token for $RELEASE-sa-hooks"
  keep fga-token "$minted"
  # The store the catalog uses: the one it is pinned to, else the newest of that name.
  STORE_ID="$(kubectl get deploy "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[?(@.name=="catalog")].env[?(@.name=="RASK_FGA_STORE_ID")].value}' 2>/dev/null || true)"
  [ -n "$STORE_ID" ] || STORE_ID="$(curl -s -m 10 -H @- "http://$FGA/stores?name=lance-catalog" <<<"Authorization: Bearer $(cat "$CREDENTIALS/fga-token")" | uv run python -c "
import json, sys
from lakehouse.governed.auth.write_model import STORE_NAME
from lakehouse.governed.fga_provision import newest_store
named = newest_store(json.load(sys.stdin).get('stores') or [], STORE_NAME)
print(named['id'] if named else '')" 2>/dev/null || true)"
  [ -n "$STORE_ID" ] && export LANCE_E2E_FGA_STORE_ID="$STORE_ID"
fi
# A service identity that authenticates and holds no grant: the console's ServiceAccount, which no tuple names.
SA_AUDIENCE="$(kubectl get deploy "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[?(@.name=="catalog")].env[?(@.name=="RASK_SA_AUDIENCE")].value}' 2>/dev/null || true)"
if [ -n "$SA_AUDIENCE" ]; then
  # The catalog refuses a token minted for longer than an hour (`auth.serviceAccountMaxTokenSeconds`).
  minted="$(kubectl create token "$RELEASE-sa-console" --audience "$SA_AUDIENCE" --duration 1h)" \
    || fail "could not mint a $SA_AUDIENCE token for $RELEASE-sa-console"
  keep service-token "$minted"
fi
export LANCE_E2E_CREDENTIALS="$CREDENTIALS"
export LANCE_E2E_OIDC_CLIENT_ID="$DEX_CLIENT"
export LANCE_E2E_OIDC_AUDIENCE="$OIDC_AUDIENCE"
export LANCE_E2E_PROJECT="${LANCE_E2E_PROJECT:-acme}"
export LANCE_E2E_RELEASE="$RELEASE"
LANCE_E2E_RELEASE_NAMESPACE="$(kubectl config view --minify -o jsonpath='{..namespace}' 2>/dev/null || true)"
export LANCE_E2E_RELEASE_NAMESPACE="${LANCE_E2E_RELEASE_NAMESPACE:-default}"
# The estate's own warehouse, which belongs to no project.
ESTATE_WAREHOUSE="$(uv run python -c "from lakehouse.governed.settings import ESTATE_WAREHOUSE; print(ESTATE_WAREHOUSE)")" \
  || fail "could not read the estate's own warehouse from the lakehouse package"
# Never export AWS_* here: every client would pick it up, and a vended session missing a key would sign with it.
export LANCE_E2E_S3_BUCKET="${LANCE_E2E_S3_BUCKET:-lance-catalog}"
export LANCE_E2E_S3_REGION="${LANCE_E2E_S3_REGION:-us-east-1}"

# The catalog under the other names the suites read.
export LANCE_E2E_AUTH_SERVER="http://$CATALOG"
export LANCE_REST_E2E_URL="http://$CATALOG"

# The warehouse the suites create their namespaces in, the first segment of each name: the project's oldest active one, else
# the estate's own. A page that cannot be read ends the search with what was read.
WAREHOUSE="$(printf '%s\n' "$ALICE" | E2E_CATALOG_URL="http://$CATALOG" uv run python -c "
import json, os, sys, urllib.parse, urllib.request
token = sys.stdin.readline().strip()
records, following = [], None
while True:
    query = '?' + urllib.parse.urlencode({'page_token': following}) if following else ''
    request = urllib.request.Request(os.environ['E2E_CATALOG_URL'] + '/management/v1/warehouses' + query, headers={'authorization': 'Bearer ' + token})
    try:
        with urllib.request.urlopen(request, timeout=15) as answer:
            page = json.load(answer)
    except Exception:
        break
    if not isinstance(page, dict) or not isinstance(page.get('warehouses'), list):
        break
    records.extend(page['warehouses'])
    following = page.get('page_token')
    if not isinstance(following, str) or not following:
        break
project = os.environ.get('LANCE_E2E_PROJECT', 'acme')
# ACTIVE only, and the oldest first: a suite wants the estate's settled warehouse, not one a previous e2e run minted
# and may yet remove.
matches = sorted(
    (r for r in records if isinstance(r, dict) and r.get('project') == project and r.get('status', 'active') == 'active'),
    key=lambda r: str(r.get('created_at', '')),
)
if matches:
    print(matches[0].get('id') or matches[0].get('name') or '')
" 2>/dev/null || true)"
if [ -n "$WAREHOUSE" ]; then
  export LANCE_E2E_WAREHOUSE="$WAREHOUSE"
  printf '   warehouse: %s (project %s)\n' "$WAREHOUSE" "${LANCE_E2E_PROJECT:-acme}"
elif [ -n "$ESTATE_WAREHOUSE" ]; then
  export LANCE_E2E_WAREHOUSE="$ESTATE_WAREHOUSE"
  printf '   note: no warehouse found for project %s — the suites create in the estate warehouse %s, which no project holds\n' "${LANCE_E2E_PROJECT:-acme}" "$LANCE_E2E_WAREHOUSE"
else
  printf '   note: no warehouse found for project %s and no estate warehouse on %s-catalog — LANCE_E2E_WAREHOUSE is unset\n' "${LANCE_E2E_PROJECT:-acme}" "$RELEASE"
fi

step "4/4 running the suites against the live estate"
# A run that names no path gets tests/e2e-py: without one, pytest takes the PATH of `--keep-drive PATH` for the run's own
# and never loads the conftest that defines the option (9.1.1).
ROOT=(tests/e2e-py)
for arg in "$@"; do
  case "$arg" in tests/* | */tests/*) ROOT=() ;; esac
done
# The multibase test needs two data bases the catalog admits (`catalog.multibase.dataBases`), so the default selection
# leaves it out where there are fewer.
BASES="$(kubectl get deploy "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[?(@.name=="catalog")].env[?(@.name=="LANCE_MULTIBASE_DATA_BASES")].value}' 2>/dev/null || true)"
IFS=, read -r -a DATA_BASES <<<"$BASES"
NOT_SERVED=()
if [ "${#DATA_BASES[@]}" -ge 2 ]; then
  export LANCE_E2E_BASE_A="${DATA_BASES[0]}" LANCE_E2E_BASE_B="${DATA_BASES[1]}"
else
  NOT_SERVED=(--deselect tests/e2e-py/test_multibase_e2e.py::test_multibase_redirects_data_and_reads_fan_out)
  printf '   the catalog admits %s data base(s), so the multibase fan-out leg is left out of the default selection\n' "${#DATA_BASES[@]}"
fi

# `--require-live` fails the run on a skip. Three markers are left out: `nats_auth` and `rustfs_provisioning` each run in a
# Dagger lane of their own, and `cleanup` waits fifteen minutes for a superseded version to stop being readable (`-m cleanup`).
[ "$#" -gt 0 ] || set -- -m "e2e and not nats_auth and not rustfs_provisioning and not cleanup" "${NOT_SERVED[@]}"
PYTHONPATH=services uv run pytest "${ROOT[@]}" "$@" -v --require-live
