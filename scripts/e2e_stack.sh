#!/usr/bin/env bash
# Install the governed stack and its platform fixtures on a kind cluster, then run the e2e suites against it. `make e2e-ci`
# and the CI job both run this.
#
# Safe to run again on an existing cluster. Env overrides: CLUSTER, RELEASE, KEEP_STACK=1.
set -euo pipefail

CLUSTER="${CLUSTER:-rask}"
RELEASE="${RELEASE:-rask}"
CATALOG_IMG="${CATALOG_IMG:-lance-rest-catalog:dev}"
TAG="${CATALOG_IMG##*:}"
# With PUBLISHED_VERSION (`0.6.0`) and PUBLISHED_CHARTS (`oci://<registry>/charts`) the lane installs that release and
# builds nothing. Its images are still side-loaded, because the chart refuses a registry's images beside the development
# fixtures (`rask.isRealDeployment`).
PUBLISHED_VERSION="${PUBLISHED_VERSION:-}"
CHART=./chart
OPERATOR_CRDS_CHART=./operator/charts/rask-operator-crds
OPERATOR_CHART=./operator/charts/rask-operator
OPERATOR_IMAGE=(--set-string image.repository=lance-operator --set-string image.tag="$TAG")
CHART_VERSION=()
if [ -n "$PUBLISHED_VERSION" ]; then
  [ -n "${PUBLISHED_CHARTS:-}" ] || { echo "!! PUBLISHED_VERSION needs PUBLISHED_CHARTS: oci://<registry>/charts" >&2; exit 2; }
  CHART="$PUBLISHED_CHARTS/rask"
  OPERATOR_CRDS_CHART="$PUBLISHED_CHARTS/rask-operator-crds"
  OPERATOR_CHART="$PUBLISHED_CHARTS/rask-operator"
  OPERATOR_IMAGE+=(--set-string image.digest=)
  CHART_VERSION=(--version "$PUBLISHED_VERSION")
fi
# published_reference <name>:<tag>: where the release published that image, by the digest its chart pins.
published_reference() {
  local name="${1%%:*}" chart="$CHART" reference='i["repository"] + "/" + sys.argv[1] + "@" + i["digests"][sys.argv[1]]'
  if [ "$name" = lance-operator ]; then
    chart="$OPERATOR_CHART"
    reference='i["repository"] + "@" + i["digest"]'
  fi
  "$(dirname "$0")/helm.sh" show values "$chart" "${CHART_VERSION[@]}" \
    | uv run --no-project --with pyyaml python -c "import sys, yaml; i = yaml.safe_load(sys.stdin)['image']; print($reference)" "$name"
}
BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.localbin"
export PATH="$BIN:$PATH"

. "$(dirname "${BASH_SOURCE[0]}")/e2e_credentials.sh"

PF_PIDS=()
cleanup() {
  local rc=$?
  rm -rf "$CREDENTIALS"
  for pid in "${PF_PIDS[@]:-}"; do kill "$pid" 2>/dev/null || true; done
  if [ $rc -ne 0 ]; then
    echo "::group::stack diagnostics (failure)"
    kubectl get pods -o wide || true
    for p in $(kubectl get pods -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}' \
                 | awk '$2!="Running" && $2!="Succeeded" {print $1}'); do
      echo "--- NOT READY: $p"
      kubectl describe pod "$p" 2>/dev/null | sed -n '/Events:/,$p' | head -15 || true
    done
    for p in $(kubectl get pods -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'); do
      ready=$(kubectl get pod "$p" -o jsonpath='{.status.containerStatuses[*].ready}' 2>/dev/null)
      case "$ready" in *false*)
        echo "--- LOGS (not-ready containers): $p"
        kubectl logs "$p" --all-containers --tail=40 2>/dev/null | head -40 || true ;;
      esac
    done
    # A test can fail while every pod is ready, and the reason is then in a running pod's warnings and errors.
    for p in $(kubectl get pods --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'); do
      records=$(kubectl logs "$p" --all-containers --prefix 2>/dev/null \
        | grep -E ' (WARNING|ERROR|CRITICAL) |"level":"(warn|warning|error|fatal)"|level=(warn|warning|error|fatal)|Traceback|panic:' \
        | tail -40 || true)
      [ -n "$records" ] && { echo "--- WARNINGS AND ERRORS (last 40): $p"; echo "$records"; }
    done
    kubectl get jobs -o wide || true
    # A failed Job's pod is gone by now, so its log comes from what was recorded during the install.
    for f in "${JOB_LOGS:-/nonexistent}".*; do
      [ -f "$f" ] && { echo "--- LOGS (job pod, recorded during the install): ${f##*.}"; cat "$f"; }
    done
    # A Secret that never appeared shows as a condition here.
    kubectl get externalsecrets -o custom-columns='NAME:.metadata.name,READY:.status.conditions[0].status,REASON:.status.conditions[0].reason,MESSAGE:.status.conditions[0].message' 2>/dev/null || true
    kubectl get secretstores -o wide 2>/dev/null || true
    echo "--- LOGS: the dev store's seed"
    kubectl logs "deploy/${RELEASE}-openbao" -c seed --tail=60 2>/dev/null || true
    echo "::endgroup::"
  fi
  # Printed on every run: image pulls, restarts and waits otherwise all read as one long `helm upgrade`.
  echo "::group::stack timeline (image pulls, restarts, created-to-Ready)"
  kubectl get events -A --field-selector reason=Pulled -o jsonpath='{range .items[*]}{.metadata.namespace}/{.involvedObject.name}: {.message}{"\n"}{end}' 2>/dev/null \
    | grep -v 'already present' || true
  kubectl get pods -A -o json 2>/dev/null | python3 -c '
import json, sys
from datetime import datetime
ts = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
for p in json.load(sys.stdin)["items"]:
    meta, status = p["metadata"], p.get("status", {})
    created = meta["creationTimestamp"]
    ready = next((c["lastTransitionTime"] for c in status.get("conditions", []) if c["type"] == "Ready" and c["status"] == "True"), None)
    restarts = sum(c.get("restartCount", 0) for c in status.get("containerStatuses", []))
    took = "%ds to Ready" % (ts(ready) - ts(created)).total_seconds() if ready else "not Ready now"
    last = ["%s=%s/%s" % (c["name"], t.get("reason"), t.get("exitCode")) for c in status.get("containerStatuses", []) if (t := c.get("lastState", {}).get("terminated"))]
    print("%s/%s: created %s, %s, restarts=%d %s" % (meta["namespace"], meta["name"], created, took, restarts, " ".join(last)))
' || true
  for p in $(kubectl get pods -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[*].restartCount}{"\n"}{end}' 2>/dev/null \
               | awk '{for (i = 2; i <= NF; i++) if ($i > 0) {print $1; break}}'); do
    echo "--- previous run of $p"
    kubectl logs "$p" --all-containers --previous --tail=5 2>/dev/null || true
  done
  echo "::endgroup::"
  if [ "${KEEP_STACK:-0}" != "1" ] && [ "${CI:-}" = "true" ]; then
    kind delete cluster --name "$CLUSTER" 2>/dev/null || true
  fi
  return $rc
}
trap cleanup EXIT

step() { echo; echo "==> $*"; }

step "1/8 chart deps + the images the render schedules (built while the cluster comes up)"
# `helm dependency build` needs every https repository Chart.yaml declares, a disabled component's too. helm resolves an
# `oci://` one without a repo add.
while read -r url; do
  [ -n "$url" ] || continue
  name="$(printf '%s' "$url" | sed -E 's#^https?://([^./]+).*#\1#')"
  helm repo add "$name" "$url" >/dev/null 2>&1 || true
done <<EOF
$(grep -oE '^\s+repository:\s+https?://\S+' chart/Chart.yaml | awk '{print $2}' | sort -u)
EOF
helm repo update >/dev/null && helm dependency build ./chart >/dev/null

# shellcheck source=scripts/stack_values.sh
. "$(dirname "$0")/stack_values.sh"
# The `observability` suite reads each service's signals, so telemetry is on here. This overrides stack_values.sh, since a
# later --set wins.
HELM_SET+=(
  --set observability.enabled=true
  --set-string observability.export.endpoint=http://otel-collector.observability:4318
)
# The sealed-store drill waits for the catalog's login at the secret store to run out: up to 21 minutes at the chart's
# default of 15m, up to 8 at 2m.
HELM_SET+=(--set-string openbao.identity.tokenTtl=2m)
# Each test that waits for the pass after a table's commits waits this hold out, five minutes at the chart's default.
HELM_SET+=(--set maintenance.queue.commitPassDelaySeconds=20)

# Every image the render names must be loaded onto the node: `image.localImages=true` renders a bare `<component>:dev`,
# which no registry holds. Each line is the image and its dockerfile stem.
SIDE_LOADED="$("$(dirname "$0")/helm.sh" template "$RELEASE" "$CHART" "${CHART_VERSION[@]}" "${HELM_SET[@]}" \
  --api-versions external-secrets.io/v1/ExternalSecret --api-versions generators.external-secrets.io/v1alpha1/Password \
  --api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret \
  | uv run python "$(dirname "$0")/side_loaded_images.py" --tag "$TAG")"
if [ -z "$SIDE_LOADED" ]; then
  echo "!! the render named no side-loaded <component>:$TAG image — image.localImages or image.tag has moved" >&2
  exit 1
fi

IMAGE_DIR="$(mktemp -d)"
build_image() {
  local img="$1" stem="$2" published=""
  if [ -n "$PUBLISHED_VERSION" ]; then
    published="$(published_reference "$img")" && [ -n "$published" ] || return 1
    echo ">> $img: the release's $published"
    bash scripts/dagger-image.sh --name "$stem" --tag "$img" --from "$published" --out "$IMAGE_DIR/$stem.tar" || return 1
    return 0
  fi
  # errexit does not act on a function called on the left of `||`, so each failure returns by itself.
  bash scripts/dagger-image.sh --name "$stem" --tag "$img" --out "$IMAGE_DIR/$stem.tar" || return 1
}
# The operator is a release of its own, so the lakehouse's render does not name its image.
SIDE_LOADED="$SIDE_LOADED
lance-operator:$TAG operator"
( while read -r img stem; do
    [ -n "$img" ] || continue
    build_image "$img" "$stem" || exit 1
  done <<<"$SIDE_LOADED" ) >"$IMAGE_DIR/build.log" 2>&1 & BUILD_PID=$!
PF_PIDS+=("$BUILD_PID")

step "2/8 cluster + platform fixtures"
kind get clusters 2>/dev/null | grep -qx "$CLUSTER" || kind create cluster --name "$CLUSTER" --config deploy/kind/kind-config.yaml --wait 180s
# Without this, helm and kubectl act on whatever cluster the environment names, the live estate included.
# RASK_EXPECT_CONTEXT makes scripts/helm.sh refuse any other context.
kind export kubeconfig --name "$CLUSTER"
export RASK_EXPECT_CONTEXT="kind-$CLUSTER"
# The object store, the secret store and Postgres start only once rask is installed, because it renders their credentials
# and seed scripts, so fixtures.sh does not wait for them. Nor does it wait for the bus, which starts at once here: with
# operator mode off it needs nothing of rask's, and does not check the credentials clients present.
"$(dirname "$0")/fixtures.sh" external-secrets nats dex openbao postgres observability

step "3/8 side-load the images"
wait "$BUILD_PID" || { cat "$IMAGE_DIR/build.log"; echo "!! an image build failed (log above)" >&2; exit 1; }
grep '^>> ' "$IMAGE_DIR/build.log" || true
# A rebuilt `:dev` image does not reach a running pod, so each archive's config and manifest digests are recorded here and
# check_fresh holds every running container to them.
FRESH="$(mktemp)"
while read -r img stem; do
  [ -n "$img" ] || continue
  digests="$(python3 -c '
import json, sys, tarfile
with tarfile.open(sys.argv[1]) as archive:
    config = json.load(archive.extractfile("manifest.json"))[0]["Config"].rsplit("/", 1)[1]
    manifest = json.load(archive.extractfile("index.json"))["manifests"][0]["digest"].split(":", 1)[1]
print(config, manifest)' "$IMAGE_DIR/$stem.tar")"
  kind load image-archive "$IMAGE_DIR/$stem.tar" --name "$CLUSTER" >/dev/null
  echo "$img $digests" >>"$FRESH"
  echo "   loaded $img (image id ${digests:0:12}…)"
done <<<"$SIDE_LOADED"
rm -rf "$IMAGE_DIR"
"$(dirname "$0")/fixtures.sh" rustfs
# A vended credential must name an address that both this runner and a pod can reach: the node's address and the store's
# NodePort.
NODE_IP="$(kubectl get node -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')"
STORE_PORT="$(kubectl get svc "$RELEASE-rustfs" -o jsonpath='{.spec.ports[?(@.name=="s3")].nodePort}')"
[ -n "$NODE_IP" ] && [ -n "$STORE_PORT" ] || { echo "!! no node address ($NODE_IP) or store NodePort ($STORE_PORT) to vend" >&2; exit 2; }
HELM_SET+=(--set-string vending.endpoint="http://$NODE_IP:$STORE_PORT")

step "4/8 deploy the governed stack (auth, maintenance and telemetry on, no client)"
# A Job that exhausts its backoff has its pod deleted, and that pod's log with it, so every Job pod's log is recorded while
# the install runs.
JOB_LOGS="$(mktemp)"
( while sleep 5; do
    for p in $(kubectl get pods -l batch.kubernetes.io/job-name -o jsonpath='{.items[*].metadata.name}' 2>/dev/null); do
      { echo "=== $p $(date -u +%T)"
        kubectl get pod "$p" -o jsonpath='{range .status.initContainerStatuses[*]}{.name} restarts={.restartCount} last={.lastState.terminated.reason}/{.lastState.terminated.exitCode} now={.state.terminated.reason}/{.state.terminated.exitCode}{"\n"}{end}{range .status.containerStatuses[*]}{.name} restarts={.restartCount} last={.lastState.terminated.reason}/{.lastState.terminated.exitCode} now={.state.terminated.reason}/{.state.terminated.exitCode}{"\n"}{end}' 2>/dev/null
        kubectl logs "$p" --all-containers --previous --tail=40 2>/dev/null
        kubectl logs "$p" --all-containers --tail=40 2>/dev/null; } > "$JOB_LOGS.$p" 2>&1 || true
    done
  done ) & PF_PIDS+=($!)
# The dev secret store is seeded by scripts this release renders, so the first sync of every ExternalSecret fails. ESO
# retries on a backoff of up to 7 minutes and does not notice the store becoming ready (v2.10.0), so wake it once the
# store is seeded.
( kubectl wait "deploy/$RELEASE-openbao" --for=condition=Available --timeout=600s >/dev/null 2>&1 || exit 0
  kubectl annotate secretstore --all "rask.dev/store-seeded=$(date +%s)" --overwrite >/dev/null 2>&1
  kubectl wait secretstore --all --for=condition=Ready --timeout=120s >/dev/null 2>&1
  kubectl annotate externalsecret --all "external-secrets.io/force-sync=$(date +%s)" --overwrite >/dev/null 2>&1
  echo "   dev store seeded at $(date -u +%T): its SecretStore revalidated and every ExternalSecret re-synced" ) & PF_PIDS+=($!)
# On a second run against the same cluster the finished pods of the first run's Jobs hold the image of that run.
kubectl delete pods -l "app.kubernetes.io/instance=$RELEASE" --field-selector=status.phase=Succeeded --ignore-not-found >/dev/null 2>&1 || true
"$(dirname "$0")/helm.sh" upgrade --install "$RELEASE" "$CHART" "${CHART_VERSION[@]}" --timeout 600s "${HELM_SET[@]}"

# On such a run only a new pod picks up the image just loaded under the same tag.
for d in issuer-mirror catalog catalog-rows maintenance-worker console; do
  kubectl delete pods -l "app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=$d" \
    --ignore-not-found >/dev/null 2>&1 || true
done

# OpenFGA first: the other services refuse every request without it, so its failure would show up as theirs.
kubectl rollout status deploy/"$RELEASE"-openfga --timeout=300s
kubectl rollout status deploy/"$RELEASE"-catalog --timeout=300s
kubectl rollout status deploy/"$RELEASE"-catalog-rows --timeout=300s
kubectl rollout status deploy/"$RELEASE"-maintenance-worker --timeout=300s

"$(dirname "$0")/helm.sh" upgrade --install rask-operator-crds "$OPERATOR_CRDS_CHART" "${CHART_VERSION[@]}" --reset-values --wait
"$(dirname "$0")/helm.sh" upgrade --install rask-operator "$OPERATOR_CHART" "${CHART_VERSION[@]}" --reset-values --wait --timeout 300s \
  "${OPERATOR_IMAGE[@]}" \
  --set-string catalog.url="http://$RELEASE-catalog.default.svc:2333"
kubectl delete pods -l "app.kubernetes.io/instance=rask-operator" --ignore-not-found >/dev/null 2>&1 || true
kubectl rollout status deploy/rask-operator --timeout=300s
kubectl apply -f deploy/tenants/local.yaml -f deploy/tenants/e2e-suites.yaml
kubectl wait --for=condition=Ready --timeout=300s -f deploy/tenants/local.yaml -f deploy/tenants/e2e-suites.yaml

# check_fresh: fail unless every running container of a side-loaded image serves the archive this run built. `imageID`
# names the config or the manifest digest, depending on how containerd recorded the import.
check_fresh() {
kubectl get pods -o json >"$FRESH.pods" || return 1
python3 -c '
import json, sys
fresh = {line.split()[0]: set(line.split()[1:]) for line in open(sys.argv[1]) if line.strip()}
checked, stale = 0, []
for pod in json.load(open(sys.argv[2]))["items"]:
    for container in pod.get("status", {}).get("containerStatuses", []):
        image = container["image"].removeprefix("docker.io/library/")
        if image not in fresh or not container.get("imageID"):
            continue
        checked += 1
        if container["imageID"].rsplit(":", 1)[-1] not in fresh[image]:
            stale.append("%s/%s: %s is not the %s this run built" % (pod["metadata"]["name"], container["name"], container["imageID"], image))
if stale or not checked:
    sys.exit("!! " + ("; ".join(stale) or "no running container serves a side-loaded image"))
print(f"   {checked} running containers serve the images this run built")
' "$FRESH" "$FRESH.pods"
}
check_fresh

step "5/8 port-forward the services the suites talk to"
# forward <service> <ports> <log>: a port-forward that is restarted when its pod is no longer a ready endpoint of the
# Service. `kubectl port-forward` binds to one pod and can stay up after it is gone, dropping every connection, and the
# drills restart these pods.
ready_pods() {
  kubectl get endpointslices -l "kubernetes.io/service-name=$1" -o json 2>/dev/null | python3 -c '
import json, sys
slices = json.load(sys.stdin).get("items") or []
print(" ".join(e["targetRef"]["name"] for s in slices for e in s.get("endpoints") or [] if (e.get("conditions") or {}).get("ready") and e.get("targetRef")))'
}
forward() {
  local service="$1" ports="$2" log="$3"
  ( trap 'kill "$child" 2>/dev/null; exit 0' TERM
    child=""
    while :; do
      pod="$(ready_pods "$service" | awk '{print $1}')"
      if [ -z "$pod" ]; then sleep 1; continue; fi
      kubectl port-forward "pod/$pod" "$ports" >>"$log" 2>&1 & child=$!
      while kill -0 "$child" 2>/dev/null && ready_pods "$service" | tr ' ' '\n' | grep -qx "$pod"; do sleep 2; done
      kill "$child" 2>/dev/null || true
      wait "$child" 2>/dev/null || true
    done ) & PF_PIDS+=($!)
}
forward "$RELEASE-catalog" 2333:2333 /tmp/pf-cat.log
forward "$RELEASE-rustfs" 9900:9000 /tmp/pf-rfs.log
forward "$RELEASE-dex" 5556:5556 /tmp/pf-dex.log
forward "$RELEASE-openfga" 8081:8080 /tmp/pf-fga.log
forward "$RELEASE-console" 3000:3000 /tmp/pf-console.log
forward rask-nats 4222:4222 /tmp/pf-nats.log
# No drill restarts the telemetry store, so a plain forward does.
kubectl -n observability port-forward svc/greptimedb 24000:4000 >>/tmp/pf-greptime.log 2>&1 & PF_PIDS+=($!)
for i in $(seq 1 40); do
  c=$(curl -s -o /dev/null -w '%{http_code}' -m2 http://localhost:2333/livez 2>/dev/null || true)
  d=$(curl -s -o /dev/null -w '%{http_code}' -m2 http://localhost:5556/dex/.well-known/openid-configuration 2>/dev/null || true)
  [ "$c" = "200" ] && [ "$d" = "200" ] && break
  sleep 2
done
echo "   catalog=$c dex=$d"
[ "$c" = "200" ] && [ "$d" = "200" ] || { echo "!! services never became ready"; exit 1; }

step "6/8 mint the suites' own store identity"
. "$(dirname "$0")/suites_store_token.sh"
STORE_TOKEN="$(suites_store_token "$RELEASE")" || { echo "!! could not mint a store token for rask-e2e-suites"; exit 1; }
keep store-token "$STORE_TOKEN"

step "7/8 mint Dex tokens + build the tenant through the catalog's doors"
mint() { password_grant http://localhost:5556/dex/token rask-web lance-catalog-secret "openid email federated:id audience:server:client_id:rask-lakehouse" "$1" password; }
ALICE="$(mint alice@example.com)"
[ -n "$ALICE" ] || { echo "!! Dex issued no token"; exit 1; }
keep token "$ALICE"

# principal_of TOKEN: the principal the token proves (`<idp-id>~<user id>`), which is what grants name, not the email.
principal_of() {
  authorized "$1" -s -m 30 http://localhost:2333/management/v1/me \
  | uv run python -c "import sys,json;print(json.load(sys.stdin).get('sub',''))"
}
PRINCIPAL="$(principal_of "$ALICE")"
# stack_values.sh derives the estate admin from the Dex fixture's files. If it differs from what alice's token proves, the
# suites cannot log in as the admin.
[ "$PRINCIPAL" = "$ADMIN_PRINCIPAL" ] || { echo "!! auth.bootstrapAdmin=$ADMIN_PRINCIPAL but alice's token proves $PRINCIPAL"; exit 1; }
ALICE_USER="$(uv run python -c "import sys; from lakehouse.governed.fga_ids import user_object; print(user_object(sys.argv[1]))" "$PRINCIPAL")"

# door TOKEN METHOD PATH BODY CODE...: one call on the catalog, which fails and prints the answer on any other code.
door() {
  local token="$1" method="$2" path="$3" body="$4" out code; shift 4
  out="$(mktemp)"
  code="$(authorized "$token" -s -o "$out" -w '%{http_code}' -m 60 -X "$method" "http://localhost:2333$path" \
    -H 'content-type: application/json' -d "$body" || true)"
  case " $* " in *" $code "*) rm -f "$out"; return 0 ;; esac
  echo "!! $method $path answered ${code:-no response}: $(head -c 400 "$out")" >&2
  rm -f "$out"
  return 1
}

# The tenant is made through the catalog's doors, so the catalog writes every grant. The ids are fixed, and a second run
# answers 409.
PROJECT=acme
WAREHOUSE=e2e-acme
door "$ALICE" POST /management/v1/projects "{\"id\":\"$PROJECT\"}" 200 201 409 || exit 1
# OpenFGA admits only a `rask-openfga` token of two ServiceAccounts, of which this is one.
FGA_TOKEN="$(kubectl create token "$RELEASE-sa-hooks" --audience rask-openfga --duration 2h)" || { echo "!! could not mint a rask-openfga token"; exit 1; }
keep fga-token "$FGA_TOKEN"
# The CLI reads the token from a config file, so it reaches no argv.
keep fga.yaml "api-token: $FGA_TOKEN"
# The newest store of that name is the one the catalog uses. Two catalog pods starting together can create two.
SID="$(fga store list --api-url http://localhost:8081 --config "$CREDENTIALS/fga.yaml" 2>/dev/null \
  | uv run python -c "import sys,json;s=[x for x in json.load(sys.stdin)['stores'] if x['name']=='lance-catalog'];print(max(s,key=lambda x:x['created_at'])['id'])")"
# OpenFGA can answer a check before it sees a tuple just written, so wait until alice's admin on the project is readable:
# the warehouse create below would otherwise sometimes answer 403.
for i in $(seq 1 30); do
  allowed="$(fga query check --api-url http://localhost:8081 --config "$CREDENTIALS/fga.yaml" --store-id "$SID" \
    "$ALICE_USER" can_create_warehouse "project:$PROJECT" 2>/dev/null \
    | uv run python -c "import sys,json;print(json.load(sys.stdin).get('allowed', False))" 2>/dev/null || echo False)"
  [ "$allowed" = "True" ] && { echo "   project:$PROJECT is alice's (can_create_warehouse=allowed, store ${SID:0:8}…)"; break; }
  [ "$i" = "30" ] && { echo "!! alice's admin on project:$PROJECT never became readable"; exit 1; }
  sleep 1
done
door "$ALICE" POST /management/v1/warehouses "{\"id\":\"$WAREHOUSE\",\"project\":\"$PROJECT\"}" 200 201 409 || exit 1
# The parent namespace the multibase suite creates under.
door "$ALICE" POST "/v1/namespace/$WAREHOUSE\$mbns/create" '{"mode":"exist_ok"}' 200 || exit 1
echo "   project $PROJECT > warehouse $WAREHOUSE > namespace $WAREHOUSE\$mbns"

step "8/8 run the guarded e2e suites against the live stack"
export LANCE_E2E_S3=http://localhost:9900
# The same store under the name the CAS and maintenance suites read.
export LANCE_E2E_S3_ENDPOINT=http://localhost:9900
export LANCE_E2E_CREDENTIALS="$CREDENTIALS"
export LANCE_E2E_CATALOG_URL=http://localhost:2333
# The same catalog under the names the lifecycle and governance suites read.
export LANCE_REST_E2E_URL=http://localhost:2333
export LANCE_E2E_AUTH_SERVER=http://localhost:2333
export LANCE_E2E_GREPTIME_URL=http://localhost:24000
# Dex serves its discovery document under /dex.
export LANCE_E2E_DEX=http://localhost:5556/dex
export LANCE_E2E_FGA=http://localhost:8081
export LANCE_E2E_FGA_STORE_ID="$SID"
export LANCE_E2E_PROJECT="$PROJECT"
# The warehouse the suites create their namespaces in: the first segment of each name (`topology.create_top_level`).
export LANCE_E2E_WAREHOUSE="$WAREHOUSE"
export LANCE_E2E_BASE_A="$BASE_A"
export LANCE_E2E_BASE_B="$BASE_B"
export LANCE_E2E_NATS_URL=nats://localhost:4222
export LANCE_E2E_RELEASE="$RELEASE"
SA_AUDIENCE="$(kubectl get deploy "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[?(@.name=="catalog")].env[?(@.name=="RASK_SA_AUDIENCE")].value}')"
# mint_service_token: a token of the console's ServiceAccount, which holds no grant. The catalog refuses one minted for
# longer than an hour (`auth.serviceAccountMaxTokenSeconds`), so each session that needs one mints its own.
mint_service_token() {
  SERVICE_TOKEN="$(kubectl create token "$RELEASE-sa-console" --audience "$SA_AUDIENCE" --duration 1h)" || { echo "!! could not mint a $SA_AUDIENCE token for $RELEASE-sa-console"; exit 1; }
  keep service-token "$SERVICE_TOKEN"
}
mint_service_token

# `--require-live` fails a session on a skip: the stack is up, so a skip means a missing variable. `--durations` names the
# slowest tests, so one that waits a timer out is seen.
PYTEST=(env PYTHONPATH=services uv run pytest -v -rs --durations=10 -p no:cacheprovider --require-live)
failed=()

# E2E_SESSIONS: `all` runs `lane` and `phase1` on this stack. CI runs those two side by side for each push, each on its own
# stack, and `cleanup` at night.
SESSIONS="${E2E_SESSIONS:-all}"
case "$SESSIONS" in
  all|lane|phase1|cleanup) ;;
  *) echo "!! E2E_SESSIONS is '$SESSIONS': all, lane, phase1 or cleanup"; exit 2 ;;
esac
runs() { [ "$SESSIONS" = all ] || [ "$SESSIONS" = "$1" ]; }

# Every module without one of these markers runs here, so a new module needs no edit:
#   phase1               the next session
#   nats_auth            `dagger call nats-auth`, which runs a bus in operator mode
#   rustfs_provisioning  `dagger call rustfs-provisioning`, on a throwaway store
#   edge                 the Gateway's routes, which this stack does not render
#   cleanup              the last session
if runs lane; then
  "${PYTEST[@]}" tests/e2e-py -m "not phase1 and not nats_auth and not rustfs_provisioning and not edge and not cleanup" \
    || failed+=("the lane's suites")
  # Two people share a table in a real browser. It needs `make install`, and once `bunx playwright install chromium`.
  (cd frontend/console && bunx playwright test --config playwright.live.config.ts) || failed+=("the console in a browser")
fi

# Phase 1's acceptance: one run of a client's pipeline and every criterion read off it. The drills (`--chaos`) each take a
# dependency of the release down and run last; `E2E_CHAOS=0` leaves them out.
if runs phase1; then
  CHAOS=(--chaos)
  [ "${E2E_CHAOS:-1}" = "1" ] || CHAOS=()
  KEPT="$(mktemp -d)/kept-drive.json"
  mint_service_token
  if "${PYTEST[@]}" tests/e2e-py -m phase1 "${CHAOS[@]}" --keep-drive "$KEPT"; then
    # `make e2e-soak` waits five minutes before it reads the kept run again; here it reads at once. It then removes the
    # kept tenant.
    LANCE_E2E_SOAK_SECONDS=0 "${PYTEST[@]}" tests/e2e-py -m soak --soak "$KEPT" || failed+=("the soak")
  else
    failed+=("Phase 1's acceptance")
  fi
fi

# Maintenance's removal of a table's old versions. A superseded version stays readable for fifteen minutes
# (`vending.ttlSeconds`), and the test waits that out, so `all` leaves it out.
if [ "$SESSIONS" = cleanup ]; then
  "${PYTEST[@]}" tests/e2e-py -m cleanup || failed+=("the clean-up")
fi

if [ "${#failed[@]}" -gt 0 ]; then
  echo
  echo "!! FAIL: $(IFS=,; echo "${failed[*]}")"
  exit 1
fi
echo
echo "✓ e2e stack green on the lakehouse alone (sessions: $SESSIONS)"
