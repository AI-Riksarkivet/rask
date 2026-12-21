#!/usr/bin/env bash
# The e2e stack + suite runner — the SINGLE definition used by BOTH `make e2e-ci` and the CI job,
# so "it passed in CI" and "it passed on my machine" cannot diverge (the repo's dagger/auth-e2e pattern).
#
# WHY THIS EXISTS (docs/adr/0001-p0-1-why-e2e-stack-sh-exists-live-verify-honesty.md P0.1): every "live-verified" claim in this repo rested on a
# MANUAL terminal run while `ci.yml` ran `pytest -m "not e2e"`. Nothing guarded them, so a regression
# tomorrow would be silent. This script makes the live proof an artifact that runs on every push.
#
# It brings up the GOVERNED stack (Dex OIDC + OpenFGA + NATS + RustFS + OpenBao) on kind with the feature
# flags the suites need, seeds the exact grants/buckets they assume, then runs every tests/e2e-py module the lane can
# serve, Phase 1's acceptance (`-m phase1`, XC-090) and its soak, each in a session of its own (ADR 0167), on the
# lakehouse and its platform fixtures alone, with no client installed (XC-183).
#
# The telemetry chain is on (ADR 0214): each service exports to the observability fixture's Collector and store, where the
# `observability` suite reads each service's signals. Maintenance is on, because a commit's pass on the deployed queue
# is a lakehouse claim (`tests/e2e-py/test_maintenance_e2e.py`).
#
# Idempotent: safe to re-run against an existing cluster. Env overrides: CLUSTER, RELEASE, KEEP_STACK=1.
set -euo pipefail

CLUSTER="${CLUSTER:-rask}"
RELEASE="${RELEASE:-rask}"
CATALOG_IMG="${CATALOG_IMG:-lance-rest-catalog:dev}"
TAG="${CATALOG_IMG##*:}"
# A PUBLISHED RELEASE IN PLACE OF THIS TREE'S BUILD ([[XC-241]]): with PUBLISHED_VERSION (`0.6.0`) and PUBLISHED_CHARTS
# (`oci://<registry>/charts`) the lane installs that release's three charts and builds nothing: each image the render
# schedules is fetched from the release's registry by the digest its chart pins and side-loaded under the name the
# render asks for. The node cannot pull them itself here, because the chart refuses a registry's images beside the
# development stand-ins this lane installs (`rask.isRealDeployment`).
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
# The reference a release published the image `<name>:<tag>` at, read off the values of the chart that pins it.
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
    # Dump EVERY not-ready pod, not a hardcoded list. A hardcoded dump of the app pods is why two 12-minute
    # CI round-trips told us nothing: the pod actually blocking the stack was OpenFGA, and we never looked at
    # it. A diagnostic that only reports the components you already suspected cannot find a surprise.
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
    # A test can fail against a stack whose every pod is ready: a door answered 503 because something it called did
    # not answer in time. The reason is the record the service wrote at that moment, so every running pod's warnings
    # and errors are printed as well, from every container, whichever component wrote them.
    for p in $(kubectl get pods --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'); do
      records=$(kubectl logs "$p" --all-containers --prefix 2>/dev/null \
        | grep -E ' (WARNING|ERROR|CRITICAL) |"level":"(warn|warning|error|fatal)"|level=(warn|warning|error|fatal)|Traceback|panic:' \
        | tail -40 || true)
      [ -n "$records" ] && { echo "--- WARNINGS AND ERRORS (last 40): $p"; echo "$records"; }
    done
    kubectl get jobs -o wide || true   # the OpenFGA migration is a post-install HOOK job — surface its state
    # A failed hook Job's pod is gone by now, so the not-ready loop above never prints its log, and that log is the only
    # account of why it failed: the install recorded it.
    for f in "${JOB_LOGS:-/nonexistent}".*; do
      [ -f "$f" ] && { echo "--- LOGS (job pod, recorded during the install): ${f##*.}"; cat "$f"; }
    done
    # Every credential a pod mounts arrives through an ExternalSecret from the dev store: a Secret that never appeared is
    # a condition here, and the store's seed log says what it wrote.
    kubectl get externalsecrets -o custom-columns='NAME:.metadata.name,READY:.status.conditions[0].status,REASON:.status.conditions[0].reason,MESSAGE:.status.conditions[0].message' 2>/dev/null || true
    kubectl get secretstores -o wide 2>/dev/null || true
    echo "--- LOGS: the dev store's seed"
    kubectl logs "deploy/${RELEASE}-openbao" -c seed --tail=60 2>/dev/null || true
    echo "::endgroup::"
  fi
  # WHERE THE STACK'S TIME WENT, on every run: the lane's budget is set by its slowest bring-up, and a pull, a restart
  # and a dependency wait all read as one long `helm upgrade` unless each is printed. kubelet's `Pulled` event names the
  # pull's own duration; a pod's restarts and its created-to-Ready span name the waits.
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
  # What a restarted container said before it died: the reason a bring-up waited.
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

# --------------------------------------------------------------------------------------------------
step "1/8 chart deps + the images the render schedules (built while the cluster comes up)"
# EVERY https REPOSITORY `chart/Chart.yaml` DECLARES, derived rather than listed. `helm dependency
# build` needs each one even when the component is disabled, and a hand-written list is a second copy
# of the chart's own dependency set: measured 2026-09-24, it named five of the nine, so the lane died
# on `no repository definition for https://nvidia.github.io/k8s-device-plugin,
# https://ray-project.github.io/kuberay-helm/` the first time it ran in five days. A tenth subchart
# cannot break this now. `oci://` repositories are skipped — helm resolves those without a repo add.
while read -r url; do
  [ -n "$url" ] || continue
  name="$(printf '%s' "$url" | sed -E 's#^https?://([^./]+).*#\1#')"
  helm repo add "$name" "$url" >/dev/null 2>&1 || true
done <<EOF
$(grep -oE '^\s+repository:\s+https?://\S+' chart/Chart.yaml | awk '{print $2}' | sort -u)
EOF
helm repo update >/dev/null && helm dependency build ./chart >/dev/null

# The governed stack's values, shared with scripts/install_from_empty.sh so the two lanes install one shape.
# shellcheck source=scripts/stack_values.sh
. "$(dirname "$0")/stack_values.sh"
# THE TELEMETRY CHAIN IS ON IN THIS LANE (ADR 0214): each service exports, as itself, to the observability fixture's
# Collector, the stand-in for a platform's OTLP gateway, as the dev estate's do (deploy/values-local.yaml names the same
# endpoint), so the `observability` suite reads each service's metric, trace and logs where the gateway delivered them.
# Set after stack_values.sh, whose `observability.enabled=false` the empty-cluster install keeps: a later --set wins.
HELM_SET+=(
  --set observability.enabled=true
  --set-string observability.export.endpoint=http://otel-collector.observability:4318
)
# A STORE LOGIN OF TWO MINUTES IN THIS LANE, where the chart's default is fifteen. Criterion 5's sealed-store drill waits
# for the catalog to stop signing, which it does only once the login the store last admitted it under has run out and
# its key is read again (ADR 0203; `tests/e2e-py/chaos.py::signer_drop_seconds` reads the lease off the release). At
# the default that wait is up to 21 minutes of every push; at two minutes it is up to 8, with the same code path.
HELM_SET+=(--set-string openbao.identity.tokenTtl=2m)

# EVERY SIDE-LOADED IMAGE THE CHART SCHEDULES, derived from the render rather than a list kept here.
# `image.localImages=true` means a bare `<component>:dev` resolves on the NODE, so an image this
# script does not build cannot be pulled from anywhere: containerd asks Docker Hub for
# `docker.io/library/web-console:dev`, is told `pull access denied, repository does not exist`, and
# the pod sits in ImagePullBackOff forever. Measured 2026-09-24 on `e2e-stack`: the overlay schedules
# seven rask images and this script built one. A hand-kept list is exactly what drifted, so the list
# is the render's and a new service joins it by existing. `$HELM_SET` is the SAME array the upgrade
# below uses, so the set built and the set deployed cannot disagree.
# EXTRACTED BY PARSING THE RENDER, not by matching its text: every chart call site passes
# `rask.image` through `quote`, so a reference arrives here as `image: "lance-rest-catalog:dev"` and a filter
# anchored on the unquoted scalar matches none of them. `scripts/side_loaded_images.py` is that
# parse, shared with the gate that pins it, and it emits the dockerfile stem beside each image so
# this loop needs to know neither rule. `--tag` comes from $CATALOG_IMG so one variable decides the
# tag this script builds and the tag it looks for.
SIDE_LOADED="$("$(dirname "$0")/helm.sh" template "$RELEASE" "$CHART" "${CHART_VERSION[@]}" "${HELM_SET[@]}" \
  --api-versions external-secrets.io/v1/ExternalSecret --api-versions generators.external-secrets.io/v1alpha1/Password \
  --api-versions generators.external-secrets.io/v1alpha1/VaultDynamicSecret \
  | uv run python "$(dirname "$0")/side_loaded_images.py" --tag "$TAG")"
# AN EXPLICIT CHECK, because an empty set is not an empty amount of work — it means this script is
# about to deploy images it never built, and every pod that needs one sits in ImagePullBackOff.
if [ -z "$SIDE_LOADED" ]; then
  echo "!! the render named no side-loaded <component>:$TAG image — image.localImages or image.tag has moved" >&2
  exit 1
fi

# BUILT AS TARBALLS, IN THE BACKGROUND. No build needs the cluster, so they run while kind and the fixtures come up, and
# `--out` hands each one over as an OCI archive the node imports directly: no image passes through a docker daemon.
IMAGE_DIR="$(mktemp -d)"
IMAGE_CACHE="${E2E_IMAGE_CACHE:-$HOME/.cache/rask-e2e-images}"
mkdir -p "$IMAGE_CACHE"
build_image() {
  local img="$1" stem="$2" dockerfile=".docker/$2.dockerfile" kept="" published=""
  if [ -n "$PUBLISHED_VERSION" ]; then
    published="$(published_reference "$img")" && [ -n "$published" ] || return 1
    echo ">> $img: the release's $published"
    bash scripts/dagger-image.sh --name "$stem" --tag "$img" --from "$published" --out "$IMAGE_DIR/$stem.tar" || return 1
    return 0
  fi
  # A dockerfile that copies nothing from the build context is a function of its own text and the pinned sources it
  # names, so its archive is kept across runs under the hash of that text and of the script that writes the archive
  # (`E2E_IMAGE_CACHE`, which CI restores). Every other image is built from this checkout, every run.
  if ! grep -vE -- '--from=' "$dockerfile" | grep -qE '^[[:space:]]*(COPY|ADD)[[:space:]]'; then
    kept="$IMAGE_CACHE/$stem-$(cat "$dockerfile" scripts/dagger-image.sh | sha256sum | cut -c1-16).tar"
    echo "$kept" >>"$IMAGE_DIR/kept"
    if [ -f "$kept" ]; then
      cp "$kept" "$IMAGE_DIR/$stem.tar"
      echo ">> $img: kept build of $dockerfile reused ($kept)"
      return
    fi
  fi
  # A failed build fails the function: it is called on the left of `||`, where errexit does not act, so without the
  # return the test below would answer for it and the lane would go on to load an archive that was never written.
  bash scripts/dagger-image.sh --name "$stem" --tag "$img" --out "$IMAGE_DIR/$stem.tar" || return 1
  [ -z "$kept" ] || cp "$IMAGE_DIR/$stem.tar" "$kept"
}
# THE RASK OPERATOR (ADR 0235) is a release of its own (operator/charts/rask-operator), so the lakehouse's render names
# no image of it: the lane adds its image here, built and loaded like the rest. It reconciles the tenants
# deploy/tenants/e2e-suites.yaml declares, which the live suites read back.
SIDE_LOADED="$SIDE_LOADED
lance-operator:$TAG operator"
( while read -r img stem; do
    [ -n "$img" ] || continue
    build_image "$img" "$stem" || exit 1
  done <<<"$SIDE_LOADED" ) >"$IMAGE_DIR/build.log" 2>&1 & BUILD_PID=$!
PF_PIDS+=("$BUILD_PID")

step "2/8 cluster + platform fixtures"
kind get clusters 2>/dev/null | grep -qx "$CLUSTER" || kind create cluster --config deploy/kind/kind-config.yaml --wait 180s
# THE CLUSTER THIS SCRIPT MEANS ([[XC-057]]). Without it every helm and kubectl call below inherits
# whatever the environment has, and `scripts/helm.sh` defaults that to the LIVE k3s estate — so this
# script created a kind cluster and then upgraded the live release instead, measured 2026-09-23.
# `kind export kubeconfig` writes the context; RASK_EXPECT_CONTEXT is what makes helm.sh refuse if
# anything later repoints it.
kind export kubeconfig --name "$CLUSTER"
export RASK_EXPECT_CONTEXT="kind-$CLUSTER"
# THE EXTERNAL SECRETS OPERATOR AND THE NATS BUS, platform prerequisites the chart refuses to render without
# ([[XC-004]], [[XC-129]]). This throwaway cluster stands in for the platform, so the lane installs them
# from the same fixtures `make k3s-up` uses (deploy/fixtures/external-secrets, nats), each on its own release,
# before rask. fixtures.sh waits for each, so the bus is Ready before any rask pod exists. The bus runs with
# operator mode off (the fixture's default), so it takes the credentials rask's clients present without checking them.
# Dex, the dev OIDC issuer the lane mints its tokens from, the dev object store and the dev secret store are fixtures too
# ([[XC-131]]), and so is the Postgres holding the catalog's database and OpenFGA's store. The stores and that Postgres
# start once rask is installed (the object store's root credential, the secret store's seed scripts and the Postgres
# passwords are rask's), so fixtures.sh does not wait for them; the Postgres's provisioning Job creates the catalog's
# database and roles then, which the catalog's migration Job and its pods' init step wait for.
# The observability fixture is the gateway every rask service exports to and its store (ADR 0214, ADR 0215), Ready before
# any rask pod exports to it.
"$(dirname "$0")/fixtures.sh" external-secrets nats dex openbao postgres observability

step "3/8 side-load the images"
wait "$BUILD_PID" || { cat "$IMAGE_DIR/build.log"; echo "!! an image build failed (log above)" >&2; exit 1; }
grep '^>> ' "$IMAGE_DIR/build.log" || true
# A kept build whose dockerfile has since changed is never asked for again; drop it so the kept set stays this run's.
for f in "$IMAGE_CACHE"/*.tar; do
  [ -z "$PUBLISHED_VERSION" ] || break
  if [ -f "$f" ] && ! grep -qxF "$f" "$IMAGE_DIR/kept" 2>/dev/null; then rm -f "$f"; fi
done
# EXPLICIT import + digest record: the same-":dev"-tag gotcha (a rebuilt tag does NOT update a running pod under
# IfNotPresent) has bitten this repo repeatedly. Each archive is named by `dagger-image.sh --tag`, so kind imports it
# under the name the render asks for; its config and manifest digests are recorded here and every running container
# is held to them after the rollout, so a silent no-op import cannot serve old code under the new tag.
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
# The object store runs the upstream RustFS image its fixture pins by digest, which the node pulls itself.
"$(dirname "$0")/fixtures.sh" rustfs
# A VENDED CREDENTIAL NAMES AN ADDRESS BOTH SIDES REACH THE STORE AT: the node's own address and the store's NodePort, as
# on the estate. The scenario's stock client writes from this runner, and an in-cluster client of the catalog reads from
# its pod, where a port-forward on the runner answers nothing. The catalog's own
# `rask-rustfs:9000` resolves only in the cluster (`vending.endpoint`, LH-489). Every other suite here brings its own
# storage options, through the port-forward below.
NODE_IP="$(kubectl get node -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}')"
STORE_PORT="$(kubectl get svc "$RELEASE-rustfs" -o jsonpath='{.spec.ports[?(@.name=="s3")].nodePort}')"
[ -n "$NODE_IP" ] && [ -n "$STORE_PORT" ] || { echo "!! no node address ($NODE_IP) or store NodePort ($STORE_PORT) to vend" >&2; exit 2; }
HELM_SET+=(--set-string vending.endpoint="http://$NODE_IP:$STORE_PORT")

step "4/8 deploy the governed stack (auth ON, #3-A/#3-B/#4 flags ON, maintenance ON, telemetry ON, no client)"
# HISTORY: `--wait` used to DEADLOCK on a fresh cluster, which is why this job never once passed in CI.
# helm's order is: apply manifests → (--wait) block until every resource is Ready → run post-install hooks.
# The OpenFGA schema migration WAS a post-install hook, and the OpenFGA server cannot become Ready until its
# schema exists. So --wait blocked on OpenFGA, OpenFGA blocked on the migration, and the migration blocked on
# --wait. It "worked" on a long-lived local cluster only because a PREVIOUS install had already migrated the
# database, so the server came up Ready immediately and the deadlock never armed. Textbook works-on-my-machine.
# FIXED IN THE CHART (2026-07-28): the four bootstrap Jobs are ordinary release resources now, applied in the
# same wave as the servers they unblock — see "BOOTSTRAP JOBS" in chart/templates/_helpers.tpl. `helm install
# --wait` is safe with no wrapper. This script still omits it, for a DIFFERENT and still-real reason: the app pods
# that come up in the first wave are deleted below so a same-tag image is pulled again, so
# waiting on them here would only buy a wait we then throw away. The explicit rollout waits are the ones that
# matter. Do not re-read this as "the deadlock is still there".
# SIDE-LOADED, SO THE CHART HAS TO BE TOLD. The images above are built by Dagger and imported into the
# kind node's containerd at `:dev`, which is exactly what `image.localImages` means:
# a bare `<component>:<tag>` reference that resolves on the NODE rather than at a registry. Without it
# `rask.image` refuses the render outright — `image.repository must be set to a registry ... or set
# image.localImages=true` — and the lane dies at `helm upgrade` having already built and loaded every
# image it needs. Measured 2026-09-24 on a kind lane, the first run that got past the kubeconfig guard
# far enough to reach a deploy.
# A COMMENT CANNOT GO INSIDE THE INVOCATION: a `#` line inside a backslash continuation ends
# the command and turns every following line into its own, which `bash -n` accepts.
# A Job that exhausts its backoff has its pod deleted, and that pod's log with it: record every Job pod's log (the attempt
# before a restart too) while the install runs, for the failure diagnostics to print.
JOB_LOGS="$(mktemp)"
( while sleep 5; do
    for p in $(kubectl get pods -l batch.kubernetes.io/job-name -o jsonpath='{.items[*].metadata.name}' 2>/dev/null); do
      { echo "=== $p $(date -u +%T)"
        kubectl get pod "$p" -o jsonpath='{range .status.initContainerStatuses[*]}{.name} restarts={.restartCount} last={.lastState.terminated.reason}/{.lastState.terminated.exitCode} now={.state.terminated.reason}/{.state.terminated.exitCode}{"\n"}{end}{range .status.containerStatuses[*]}{.name} restarts={.restartCount} last={.lastState.terminated.reason}/{.lastState.terminated.exitCode} now={.state.terminated.reason}/{.state.terminated.exitCode}{"\n"}{end}' 2>/dev/null
        kubectl logs "$p" --all-containers --previous --tail=40 2>/dev/null
        kubectl logs "$p" --all-containers --tail=40 2>/dev/null; } > "$JOB_LOGS.$p" 2>&1 || true
    done
  done ) & PF_PIDS+=($!)
# THE DEV STORE COMES UP AFTER THE SECRETS THAT READ IT. The dev OpenBao is seeded by scripts this release renders, so
# every ExternalSecret and the SecretStore exist before the store can answer, and each first sync fails. ESO retries a
# failure on a doubling backoff (1 s base, 7 min cap, `pkg/controllers/common.BuildRateLimiter`), an ExternalSecret
# syncs only once its store reads Ready (`secretstore.assertStoreIsUsable`), and nothing wakes either when the store
# becomes usable — ESO v2.10.0 does not watch the store from the ExternalSecret controller. So a Secret appeared at the
# next doubling step after the store was ready: measured 2026-10-16, AGE waited 74 s on one run and 267 s on the next for
# the same store. A platform's store exists before rask installs, so this is the dev bring-up's alone. Once the store's
# own readiness says it is seeded, the lane wakes both controllers through ESO's update watch and its `force-sync`.
( kubectl wait "deploy/$RELEASE-openbao" --for=condition=Available --timeout=600s >/dev/null 2>&1 || exit 0
  kubectl annotate secretstore --all "rask.dev/store-seeded=$(date +%s)" --overwrite >/dev/null 2>&1
  kubectl wait secretstore --all --for=condition=Ready --timeout=120s >/dev/null 2>&1
  kubectl annotate externalsecret --all "external-secrets.io/force-sync=$(date +%s)" --overwrite >/dev/null 2>&1
  echo "   dev store seeded at $(date -u +%T): its SecretStore revalidated and every ExternalSecret re-synced" ) & PF_PIDS+=($!)
"$(dirname "$0")/helm.sh" upgrade --install "$RELEASE" "$CHART" "${CHART_VERSION[@]}" --timeout 600s "${HELM_SET[@]}"

# Recreate the app pods. Pod DELETE, not `rollout restart`: on a re-run against an existing cluster a rebuilt
# same-tag image only lands on a freshly-scheduled pod, and delete forces that reschedule to pull the just-loaded
# digest from the node cache (IfNotPresent) — the kind same-tag staleness fix (memory: kind-same-tag-image-gotcha).
for d in catalog maintenance-worker console; do
  kubectl delete pods -l "app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=$d" \
    --ignore-not-found >/dev/null 2>&1 || true
done

# Explicit readiness, in dependency order. OpenFGA FIRST: its post-install migration must land before the
# server can serve, and every governed app fails closed without it — so if it is not up, everything
# downstream crash-loops and the real cause is buried under a pile of secondary failures.
kubectl rollout status deploy/"$RELEASE"-openfga --timeout=300s
kubectl rollout status deploy/"$RELEASE"-catalog --timeout=300s
kubectl rollout status deploy/"$RELEASE"-maintenance-worker --timeout=300s

# THE TENANTS ARE RESOURCES, NOT CHART VALUES (ADR 0235): the operator's CRD release and its own release, then the
# tenant files, each waited Ready, so the suites read the estate the operator converged. Its ServiceAccount is the one
# deploy/values-e2e-suites.yaml grants the estate role `operator`.
"$(dirname "$0")/helm.sh" upgrade --install rask-operator-crds "$OPERATOR_CRDS_CHART" "${CHART_VERSION[@]}" --reset-values --wait
"$(dirname "$0")/helm.sh" upgrade --install rask-operator "$OPERATOR_CHART" "${CHART_VERSION[@]}" --reset-values --wait --timeout 300s \
  "${OPERATOR_IMAGE[@]}" \
  --set-string catalog.url="http://$RELEASE-catalog.default.svc:2333"
# Its pods are recreated as the app pods are above: an unchanged release rolls nothing, and a rebuilt same-tag image
# reaches only a freshly scheduled pod.
kubectl delete pods -l "app.kubernetes.io/instance=rask-operator" --ignore-not-found >/dev/null 2>&1 || true
kubectl rollout status deploy/rask-operator --timeout=300s
kubectl apply -f deploy/tenants/local.yaml -f deploy/tenants/e2e-suites.yaml
kubectl wait --for=condition=Ready --timeout=300s -f deploy/tenants/local.yaml -f deploy/tenants/e2e-suites.yaml

# Every running container of a side-loaded image must serve the archive this run built — the definitive proof the whole
# suite tests fresh code, not a stale same-tag image (the failure mode this guard exists for). A container's `imageID`
# names either digest depending on how containerd recorded the import, so both recorded above are accepted.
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
# A FORWARD FOLLOWS ITS SERVICE'S READY POD. `kubectl port-forward` binds to one pod for its life, and when that pod goes
# the forward can stay up and drop every connection it accepts (measured on this lane: `RemoteDisconnected` on every call
# through a service's forward once a drill had scaled it down and back). Criterion 5's drills restart the pods behind
# each of these, so each forward names the pod it binds, and is restarted once that pod is no longer a ready endpoint of
# its Service. The loop kills its forward when the lane's cleanup stops it.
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
# The object store fixture's StatefulSet and Service, `rask-rustfs` (deploy/fixtures/rustfs).
forward "$RELEASE-rustfs" 9900:9000 /tmp/pf-rfs.log
forward "$RELEASE-dex" 5556:5556 /tmp/pf-dex.log
forward "$RELEASE-openfga" 8081:8080 /tmp/pf-fga.log
# The bus `nats.url` names (stack_values.sh): criterion 4's module reads its streams and publishes on it.
forward rask-nats 4222:4222 /tmp/pf-nats.log
# The store behind the Collector, in the fixture's own namespace, which no drill restarts: the `observability` suite
# reads rask's signals there.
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
# NO ROOT PAIR LEAVES THE STORE ([[XC-081]]). The #3-B data buckets are the provisioning hook's (`catalog.multibase.dataBases`,
# which scripts/stack_values.sh declares), and a suite reaches the store as `rask-e2e-suites` through a token it exchanges
# at the store's STS.
. "$(dirname "$0")/suites_store_token.sh"
STORE_TOKEN="$(suites_store_token "$RELEASE")" || { echo "!! could not mint a store token for rask-e2e-suites"; exit 1; }
keep store-token "$STORE_TOKEN"

step "7/8 mint Dex tokens + build the tenant through the catalog's doors"
mint() { password_grant http://localhost:5556/dex/token rask-web lance-catalog-secret "openid email federated:id audience:server:client_id:rask-lakehouse" "$1" password; }
ALICE="$(mint alice@example.com)"
[ -n "$ALICE" ] || { echo "!! Dex issued no token"; exit 1; }
keep token "$ALICE"

# The FGA subject is the principal the token proves (`<idp-id>~<user id>`, LH-063), NOT the email — granting the
# email authorizes nobody. The catalog names it: `/management/v1/me` answers the principal its connector map derives.
principal_of() {
  authorized "$1" -s -m 30 http://localhost:2333/management/v1/me \
  | uv run python -c "import sys,json;print(json.load(sys.stdin).get('sub',''))"
}
PRINCIPAL="$(principal_of "$ALICE")"
# The install named the estate admin from the Dex fixture before Dex existed (stack_values.sh); the catalog says who
# Dex's token proves. A mismatch is an estate whose admin is nobody the suites can log in as.
[ "$PRINCIPAL" = "$ADMIN_PRINCIPAL" ] || { echo "!! auth.bootstrapAdmin=$ADMIN_PRINCIPAL but alice's token proves $PRINCIPAL"; exit 1; }
# The OpenFGA user a principal is, through the one seam every tuple writer uses.
ALICE_USER="$(uv run python -c "import sys; from lakehouse.governed.fga_ids import user_object; print(user_object(sys.argv[1]))" "$PRINCIPAL")"

# One call on a catalog door; success is any of the codes named, anything else prints the answer and fails.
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

# THE TENANT, BUILT THE WAY A USER BUILDS ONE: project, then warehouse, then namespaces, each through its door, so every
# grant the suites write with is the one the catalog writes, and no tuple is written by hand. Fixed ids rather than one
# per run: a re-run against this cluster converges, and 409 is that convergence.
PROJECT=acme
WAREHOUSE=e2e-acme
door "$ALICE" POST /management/v1/projects "{\"id\":\"$PROJECT\"}" 200 201 409 || exit 1
# NEWEST store of that name — the same selector lakehouse.governed.fga_provision.provision uses (max created_at), so a boot-race
# double-create (two catalog pods provisioning against a freshly-rolled OpenFGA) can never make the seeder
# and the serving catalog disagree about which store the grants live in (CI flake 2026-07-15: the CLI
# verified can_create_warehouse=allowed on stores[0] while the catalog checked its own newer store → 403).
# OpenFGA admits only a projected `rask-openfga` token ([[XC-077]]): the seeder speaks as the model hook's
# ServiceAccount, through a TokenRequest the suites re-read from the run's `fga-token` credential.
FGA_TOKEN="$(kubectl create token "$RELEASE-sa-hooks" --audience rask-openfga --duration 2h)" || { echo "!! could not mint a rask-openfga token"; exit 1; }
keep fga-token "$FGA_TOKEN"
# The CLI reads the token from a config file of the run's own (`--config`, measured on fga v0.6.4: sent as the bearer),
# so it reaches no argv.
keep fga.yaml "api-token: $FGA_TOKEN"
SID="$(fga store list --api-url http://localhost:8081 --config "$CREDENTIALS/fga.yaml" 2>/dev/null \
  | uv run python -c "import sys,json;s=[x for x in json.load(sys.stdin)['stores'] if x['name']=='lance-catalog'];print(max(s,key=lambda x:x['created_at'])['id'])")"
# The project's creator holds `admin` on it, written by the create. bob gets NOTHING on it — he is the 403 leg.
# WAIT until that grant is READABLE before using it. OpenFGA on Postgres is eventually consistent: a write returns
# BEFORE a subsequent `check` is guaranteed to see it, so the warehouse create below can 403 on a fresh stack — a race
# that makes the job "green once, flaky forever". Poll the permission the next door checks.
for i in $(seq 1 30); do
  allowed="$(fga query check --api-url http://localhost:8081 --config "$CREDENTIALS/fga.yaml" --store-id "$SID" \
    "$ALICE_USER" can_create_warehouse "project:$PROJECT" 2>/dev/null \
    | uv run python -c "import sys,json;print(json.load(sys.stdin).get('allowed', False))" 2>/dev/null || echo False)"
  [ "$allowed" = "True" ] && { echo "   project:$PROJECT is alice's (can_create_warehouse=allowed, store ${SID:0:8}…)"; break; }
  [ "$i" = "30" ] && { echo "!! alice's admin on project:$PROJECT never became readable"; exit 1; }
  sleep 1
done
door "$ALICE" POST /management/v1/warehouses "{\"id\":\"$WAREHOUSE\",\"project\":\"$PROJECT\"}" 200 201 409 || exit 1
# The parent namespace the multibase suite creates under, through the spec's own door. Its name's first segment is
# the warehouse, so it lands in the warehouse's root and its creator owns it, so alice's child creates and table
# creates under it are authorized. ExistOk keeps it on a re-run.
door "$ALICE" POST "/v1/namespace/$WAREHOUSE\$mbns/create" '{"mode":"exist_ok"}' 200 || exit 1
echo "   project $PROJECT > warehouse $WAREHOUSE > namespace $WAREHOUSE\$mbns"

step "8/8 run the guarded e2e suites against the live stack"
export LANCE_E2E_S3=http://localhost:9900
# The CAS suite reads LANCE_E2E_S3_ENDPOINT (a DIFFERENT name). It was never exported, so all 3 CAS tests
# skipped on every run — the suite named in the goal has, until now, never actually executed.
# The maintenance-on-real-S3 suite (#80) gates on the same variable. It is safe to run against the live
# store precisely because it never READS one: it creates four uuid-suffixed buckets of its own, sweeps
# only those, and deletes them — its passes expire every table it registers there, so pointing it at
# `lance-catalog` would rewrite the estate this job just seeded.
export LANCE_E2E_S3_ENDPOINT=http://localhost:9900
export LANCE_E2E_CREDENTIALS="$CREDENTIALS"
export LANCE_E2E_CATALOG_URL=http://localhost:2333
# The same catalog under the names the lifecycle and governance suites read.
export LANCE_REST_E2E_URL=http://localhost:2333
export LANCE_E2E_AUTH_SERVER=http://localhost:2333
export LANCE_E2E_GREPTIME_URL=http://localhost:24000
# WITH the /dex path prefix — that is what every suite defaults to, and what Dex actually serves the OIDC
# discovery document under. Exporting the bare host OVERRODE the correct default with a broken one, so the
# client-direct suite's reachability probe 404'd and it SKIPPED — silently, on every run.
export LANCE_E2E_DEX=http://localhost:5556/dex
export LANCE_E2E_FGA=http://localhost:8081
# The store the tenant above was seeded in, so every suite that reads OpenFGA reads that one.
export LANCE_E2E_FGA_STORE_ID="$SID"
export LANCE_E2E_PROJECT="$PROJECT"
# The warehouse the suites create their namespaces in: the first segment of each name (`topology.create_top_level`).
export LANCE_E2E_WAREHOUSE="$WAREHOUSE"
export LANCE_E2E_BASE_A="$BASE_A"
export LANCE_E2E_BASE_B="$BASE_B"
# Phase 1's criteria: the bus they read and publish on, and the release whose ServiceAccounts sign.
export LANCE_E2E_NATS_URL=nats://localhost:4222
export LANCE_E2E_RELEASE="$RELEASE"
# Criterion 2's service identity: the console's account, which no tuple names, for the audience the catalog's own door
# checks.
SA_AUDIENCE="$(kubectl get deploy "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[?(@.name=="catalog")].env[?(@.name=="RASK_SA_AUDIENCE")].value}')"
# Minted for an hour, the longest lifetime a door admits (`auth.serviceAccountMaxTokenSeconds`), and minted again before
# the session that presents it, so the token is young whatever the first session took.
mint_service_token() {
  SERVICE_TOKEN="$(kubectl create token "$RELEASE-sa-console" --audience "$SA_AUDIENCE" --duration 1h)" || { echo "!! could not mint a $SA_AUDIENCE token for $RELEASE-sa-console"; exit 1; }
  keep service-token "$SERVICE_TOKEN"
}
mint_service_token

# NO SILENT SKIPS. Every suite skips when the address or token it needs is missing, which is right on a laptop with
# nothing running and a lie here: the stack is up, so a skip means a misnamed variable and a suite that never ran.
# `--require-live` fails each session below on any skip, naming what skipped.
PYTEST=(env PYTHONPATH=services uv run pytest -v -rs -p no:cacheprovider --require-live)
failed=()

# WHICH SESSIONS RUN. `all` (the default, what `make e2e-ci` runs on a developer box) is every session on this one stack.
# CI starts the lane twice, side by side, each on a stack of its own: `lane` for every module the lane can serve and
# `phase1` for the acceptance with its drills and its soak. One stack apiece costs a second bring-up (about 10 minutes
# of runner time) and takes the two sessions' 20 minutes each off the wall clock (measured 2026-11-24, run 45401316507:
# 20m55s and 19m26s in sequence).
SESSIONS="${E2E_SESSIONS:-all}"
case "$SESSIONS" in
  all|lane|phase1) ;;
  *) echo "!! E2E_SESSIONS is '$SESSIONS': all, lane or phase1"; exit 2 ;;
esac
runs() { [ "$SESSIONS" = all ] || [ "$SESSIONS" = "$1" ]; }

# EVERY MODULE THE LANE CAN SERVE, a session of their own (ADR 0167). Chosen by the markers a module does NOT carry, so
# a new module runs on push the day it lands, and one that needs what this stack does not stand up fails the session
# under `--require-live` rather than running nowhere. Each marker left out runs elsewhere or is outside the lakehouse:
#   phase1         Phase 1's acceptance, the next session, which reads one drive of the scenario
#   nats_auth      its own lane (`dagger call nats-auth`): a broker in operator mode, which this stack's bus is not
#   rustfs_provisioning  its own lane (`dagger call rustfs-provisioning`): it provisions IAM on a throwaway store
#   edge           the Gateway's routes, which this stack does not render (stack_values.sh)
if runs lane; then
  "${PYTEST[@]}" tests/e2e-py -m "not phase1 and not nats_auth and not rustfs_provisioning and not edge" \
    || failed+=("the lane's suites")
fi

# PHASE 1'S ACCEPTANCE (XC-090), BY ITS MARKER, so a module joins the lane by carrying `phase1`: one drive of the
# bring-your-own scenario, its own claims, and every criterion read off it. Criterion 5's drills each take a dependency
# of this release down (XC-095), so the session runs them after every other test it selected (`conftest.py`), and each
# restores what it took down in a `finally`. `E2E_CHAOS=0` leaves them out while iterating. The session keeps its drive
# for the soak.
if runs phase1; then
  CHAOS=(--chaos)
  [ "${E2E_CHAOS:-1}" = "1" ] || CHAOS=()
  KEPT="$(mktemp -d)/kept-drive.json"
  mint_service_token
  if "${PYTEST[@]}" tests/e2e-py -m phase1 "${CHAOS[@]}" --keep-drive "$KEPT"; then
    # THE SOAK, AT ONCE. The deployed estate reads its kept drive again five minutes later (`make e2e-soak`); here the same
    # reading runs straight after the acceptance, so keeping and resuming a drive is exercised on every push. It removes
    # the kept tenant once it passes.
    LANCE_E2E_SOAK_SECONDS=0 "${PYTEST[@]}" tests/e2e-py -m soak --soak "$KEPT" || failed+=("the soak")
  else
    failed+=("Phase 1's acceptance")
  fi
fi

if [ "${#failed[@]}" -gt 0 ]; then
  echo
  echo "!! FAIL: $(IFS=,; echo "${failed[*]}")"
  exit 1
fi
echo
echo "✓ e2e stack green on the lakehouse alone (sessions: $SESSIONS)"
