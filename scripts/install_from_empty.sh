#!/usr/bin/env bash
# Install the development fixtures and then rask onto the cluster KUBECONFIG names, which must be empty, and wait until
# every workload is Ready.
#
# The cluster must already be able to pull the images the render names (`<component>:$TAG`): `dagger call
# install-from-empty` builds them into a registry its k3s mirrors, and `dagger call lakehouse` copies a release's there.
#
#   CHART            the chart, this tree's by default, or a published release's archive
#   VALUES           a values file of the caller's; a key HELM_SET sets wins over it
#   CONSOLE_ENABLED  false leaves the console out
#   DEX_CLIENT, DEX_CLIENT_SECRET, DEX_REDIRECT_URIS (a JSON list)
#                    a sign-in client to register with the Dex fixture
#   BUS_SIGNER       the image of the bus's signer, which runs the bus in operator mode (scripts/install_common.sh)
set -euo pipefail
cd "$(dirname "$0")/.."

RELEASE="${RELEASE:-rask}"
TAG="${TAG:-dev}"
CHART="${CHART:-./chart}"
VALUES="${VALUES:-}"
CONSOLE_ENABLED="${CONSOLE_ENABLED:-true}"
DEX_VALUES=()
if [ -n "${DEX_CLIENT:-}" ]; then
  # JSON is YAML, and json.dumps quotes whatever the secret holds.
  dex_values="$(mktemp)"
  python3 -c 'import json, os; print(json.dumps({"clients": {os.environ["DEX_CLIENT"]: {"secret": os.environ["DEX_CLIENT_SECRET"], "redirectURIs": json.loads(os.environ.get("DEX_REDIRECT_URIS") or "[]")}}}))' >"$dex_values"
  DEX_VALUES=(-- -f "$dex_values")
fi
BUS_VALUES=()
[ -z "${BUS_SIGNER:-}" ] || BUS_VALUES=(--set-string nats.url=tls://rask-nats:4222 --set-string nats.ca.configMap=rask-nats-ca)
TIMEOUT="${TIMEOUT:-900s}"
# shellcheck source=scripts/stack_values.sh
. scripts/stack_values.sh
# shellcheck source=scripts/install_common.sh
. scripts/install_common.sh

JOB_LOGS="$(mktemp -d)"
RECORDER=""
diagnose() {
  local rc=$?
  # It holds the client's secret.
  [ -n "${dex_values:-}" ] && rm -f "$dex_values"
  [ -n "$RECORDER" ] && kill "$RECORDER" 2>/dev/null
  [ "$rc" -eq 0 ] && return 0
  echo "==> install-from-empty FAILED (exit $rc)"
  print_cluster_state "$JOB_LOGS"
  return "$rc"
}
trap diagnose EXIT

echo "==> fixtures"
install_stack_fixtures "${DEX_VALUES[@]}"

echo "==> rask"
start_job_recorder "$JOB_LOGS"
scripts/helm.sh upgrade --install "$RELEASE" "$CHART" --timeout "$TIMEOUT" "${HELM_SET[@]}" "${BUS_VALUES[@]}" \
  --set "console.enabled=$CONSOLE_ENABLED" ${VALUES:+-f "$VALUES"}

echo "==> ready"
kubectl wait --for=condition=Available deploy --all --timeout="$TIMEOUT"
for s in $(kubectl get statefulsets -o name); do kubectl rollout status "$s" --timeout="$TIMEOUT"; done
# A service is Ready without the bus. The stream Jobs complete only once the bus has admitted them.
kubectl wait --for=condition=Complete job -l "app.kubernetes.io/instance=$RELEASE" --timeout="$TIMEOUT"
kubectl get pods -o wide
echo "==> rask installed from empty: $(kubectl get deploy,statefulset --no-headers | wc -l) workloads Ready"
