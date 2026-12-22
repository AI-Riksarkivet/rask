#!/usr/bin/env bash
# Install development fixtures (deploy/fixtures/<name>), each as its own Helm release, before the rask chart.
#
#   scripts/fixtures.sh <name>... [-- <extra helm args for every fixture named>]
#   scripts/fixtures.sh --vendor [<name>...]   vendor each local fixture chart's dependencies (all by default), no cluster
#
# Not for production: a fixture stands in for what a platform team runs (deploy/fixtures/README.md).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HELM="$ROOT/scripts/helm.sh"
MARK="rask.dev/fixture=not-for-production"

fixture_names() { local d; for d in "$ROOT"/deploy/fixtures/*/; do d="${d%/}"; printf '%s\n' "${d##*/}"; done; }

VENDOR_ONLY=false
if [ "${1:-}" = "--vendor" ]; then
  VENDOR_ONLY=true; shift
  if [ "$#" -eq 0 ]; then mapfile -t ALL_FIXTURES < <(fixture_names); set -- "${ALL_FIXTURES[@]}"; fi
fi

# The kubectl calls below must reach the cluster scripts/helm.sh picks, so this repeats its choice.
K3S="$HOME/.kube/k3s.yaml"
if ! "$VENDOR_ONLY" && [ -z "${KUBECONFIG:-}" ] && [ -r "$K3S" ]; then
  if [ -z "${RASK_EXPECT_CONTEXT:-}" ] || [ "$(KUBECONFIG="$K3S" kubectl config current-context 2>/dev/null || true)" = "$RASK_EXPECT_CONTEXT" ]; then
    export KUBECONFIG="$K3S"
  fi
fi
if ! "$VENDOR_ONLY" && [ -n "${RASK_EXPECT_CONTEXT:-}" ] && [ "$(kubectl config current-context)" != "$RASK_EXPECT_CONTEXT" ]; then
  echo "kubectl's context is $(kubectl config current-context), not $RASK_EXPECT_CONTEXT" >&2; exit 2
fi

NAMES=()
EXTRA=()
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--" ]; then shift; EXTRA=("$@"); break; fi
  NAMES+=("$1"); shift
done
set -- "${NAMES[@]}"
[ "$#" -gt 0 ] || { echo "usage: $0 <fixture>... (one of: $(fixture_names | tr '\n' ' '))" >&2; exit 2; }

for name in "$@"; do
  dir="$ROOT/deploy/fixtures/$name"
  [ -f "$dir/fixture.env" ] || { echo "no fixture '$name' (deploy/fixtures/$name/fixture.env)" >&2; exit 2; }
  RELEASE='' NAMESPACE='' REPO='' CHART='' VERSION='' SHARED_NAMESPACE='' SET_FILES='' WAIT=''
  # shellcheck source=/dev/null
  . "$dir/fixture.env"
  for key in RELEASE NAMESPACE CHART; do
    [ -n "${!key}" ] || { echo "deploy/fixtures/$name/fixture.env sets no $key" >&2; exit 2; }
  done
  # An upstream chart names REPO and VERSION; a fixture's own chart is a directory beside its fixture.env.
  if [ -n "$REPO" ]; then
    [ -n "$VERSION" ] || { echo "deploy/fixtures/$name/fixture.env names REPO without VERSION" >&2; exit 2; }
    SOURCE=("$CHART" --repo "$REPO" --version "$VERSION")
  else
    SOURCE=("$dir/$CHART")
    # `helm dependency build` resolves only repositories the local helm config knows, so add each one the chart declares.
    if grep -q '^dependencies:' "$dir/$CHART/Chart.yaml"; then
      REPOS=()
      while read -r repo; do
        REPOS+=("fixture-$(printf '%s' "$repo" | sha256sum | cut -c1-8)")
        "$HELM" repo add "${REPOS[-1]}" "$repo" >/dev/null
      done < <("$HELM" dependency list "$dir/$CHART" | awk 'NR > 1 && $3 ~ /^https?:/ { print $3 }' | sort -u)
      "$HELM" repo update "${REPOS[@]}" >/dev/null
      "$HELM" dependency build "$dir/$CHART" >/dev/null
    fi
  fi
  "$VENDOR_ONLY" && continue
  VALUES=()
  [ -f "$dir/values.yaml" ] && VALUES+=(-f "$dir/values.yaml")
  # SET_FILES names files outside the fixture's chart that a value is read from, as `<key>=<path from the repo root>`,
  # space-separated.
  for pair in $SET_FILES; do
    [ -f "$ROOT/${pair#*=}" ] || { echo "deploy/fixtures/$name/fixture.env: SET_FILES names ${pair#*=}, which does not exist" >&2; exit 2; }
    VALUES+=(--set-file "${pair%%=*}=$ROOT/${pair#*=}")
  done

  # Take over the objects this fixture renders that exist already, under another Helm release or none. Each is annotated
  # helm.sh/resource-policy=keep first, or the old release's next upgrade would delete it.
  #
  # A workload's selector is immutable and usually holds the release name, so a workload whose selector changes is created
  # again. A Deployment or DaemonSet is deleted. A StatefulSet is deleted with --cascade=orphan and its pods relabelled, so
  # the new one adopts them and replaces them one at a time on the same claims, and NATS JetStream keeps its quorum and
  # its data. These are annotated keep after the install.
  OWN=()
  REPARENTED=()
  RENDER="$(mktemp)"
  trap 'rm -f "$RENDER"' EXIT
  # A chart may render an object only if the cluster serves its API, so this render is given what the cluster serves, as
  # the install is: every group/version and each kind at each of them. `kubectl api-resources` names a kind at its
  # group's preferred version only. Read again for each fixture, because an earlier one can install CRDs.
  capabilities="$(python3 -c '
import json, subprocess
from concurrent.futures import ThreadPoolExecutor

def kubectl(*args):
    return subprocess.run(["kubectl", *args], check=True, stdout=subprocess.PIPE, text=True).stdout

def kinds(version):
    found = subprocess.run(["kubectl", "get", "--raw", "/api/v1" if version == "v1" else "/apis/" + version],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return {version + "/" + r["kind"] for r in json.loads(found.stdout)["resources"]} if found.returncode == 0 else set()

versions = kubectl("api-versions").split()
print("--kube-version=" + json.loads(kubectl("version", "-o", "json"))["serverVersion"]["gitVersion"])
with ThreadPoolExecutor(8) as pool:
    for api in sorted(set(versions).union(*pool.map(kinds, versions))):
        print("--api-versions=" + api)
')"
  mapfile -t CAPABILITIES <<<"$capabilities"
  "$HELM" template "$RELEASE" "${SOURCE[@]}" --namespace "$NAMESPACE" --include-crds "${CAPABILITIES[@]}" "${VALUES[@]}" "${EXTRA[@]}" >"$RENDER"
  # shellcheck disable=SC2016 # a Python program, read by python3 and not by the shell
  held="$( { kubectl get --namespace "$NAMESPACE" --ignore-not-found -o json -f "$RENDER" 2>/dev/null || true; } \
    | python3 -c '
import json, sys
release, render = sys.argv[1], sys.argv[2]

def items(raw):
    # kubectl get answers one resource as itself and several as a List; a client dry-run prints one document per
    # object, back to back.
    found, decoder, at = [], json.JSONDecoder(), 0
    raw = raw.strip()
    while raw.startswith("{", at):
        doc, at = decoder.raw_decode(raw, at)
        found += doc.get("items", []) if doc.get("kind") == "List" else [doc]
        while at < len(raw) and raw[at].isspace():
            at += 1
    return found

def selector(obj):
    labels = ((obj.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    return ",".join(f"{k}={v}" for k, v in sorted(labels.items())) or "-"

with open(render) as f:
    # A dry-run that cannot map a kind (a CRD this fixture installs, on a cluster that does not serve it yet) prints `{}`
    # in its place: an object with no kind is one the cluster holds none of, so there is nothing to hand over.
    rendered = {(o["kind"], o["metadata"]["name"]): o for o in items(f.read()) if "kind" in o}
for item in items(sys.stdin.read()):
    meta = item["metadata"]
    owner = (meta.get("annotations") or {}).get("meta.helm.sh/release-name")
    if owner == release:
        continue
    new = rendered.get((item["kind"], meta["name"]), {})
    workload = item["kind"] in {"StatefulSet", "Deployment", "DaemonSet"}
    # A selector with no matchLabels is never relabelled: it names no pods a label can move.
    changed = "-" not in (selector(item), selector(new)) and selector(item) != selector(new)
    action = "reparent" if workload and new and changed else "adopt"
    # "-" for an absent field: `read` collapses runs of blanks, so an empty namespace would shift the owner left.
    print(item["kind"], meta["name"], meta.get("namespace") or "-", owner or "-", action, selector(item), selector(new))
' "$RELEASE" <(kubectl create --dry-run=client -o json -f "$RENDER" 2>/dev/null || echo '{}'))"
  rm -f "$RENDER"
  if [ -n "$held" ]; then
    while read -r kind obj ns owner action old new; do
      NS=()
      [ "$ns" != "-" ] && NS=(--namespace "$ns")
      if [ "$action" = "reparent" ]; then
        if [ "$kind" = "StatefulSet" ]; then
          kubectl delete "$kind" "$obj" "${NS[@]}" --cascade=orphan --wait=true >/dev/null
          # shellcheck disable=SC2086 # the selector's labels are one argument each
          kubectl label pods "${NS[@]}" -l "$old" ${new//,/ } --overwrite >/dev/null
          echo ">> $name: $kind/$obj (release $owner) re-created by release $RELEASE; its pods are adopted and rolled in place"
        else
          kubectl delete "$kind" "$obj" "${NS[@]}" --wait=true >/dev/null
          echo ">> $name: $kind/$obj (release $owner) re-created by release $RELEASE"
        fi
        REPARENTED+=("$kind/$obj/$ns/$old")
        continue
      fi
      kubectl annotate "$kind" "$obj" "${NS[@]}" helm.sh/resource-policy=keep --overwrite >/dev/null
      echo ">> $name: $kind/$obj (release $owner) kept and handed to release $RELEASE"
    done <<<"$held"
    # Helm 4 applies server-side and refuses a field the object's controller has set, so it needs --force-conflicts too.
    # The controller sets such a field again. Helm 3 has no such flag.
    OWN=(--take-ownership)
    major="$("$HELM" version --template '{{.Version}}')" || { echo "!! helm version failed" >&2; exit 2; }
    major="${major#v}"; major="${major%%.*}"
    [[ "$major" =~ ^[0-9]+$ ]] || { echo "!! cannot read helm's major version from '$major'" >&2; exit 2; }
    [ "$major" -ge 4 ] && OWN+=(--force-conflicts)
  fi

  echo ">> fixture $name: ${SOURCE[*]} as release $RELEASE in $NAMESPACE"
  # WAIT=false is for a fixture whose pod needs something rask's own install creates, such as the object store's root
  # credential. --reset-values, so nothing an earlier install was given stays on. A failed install has still created the
  # workloads, and the old release's next upgrade would delete them, so they are marked keep below before its status is
  # returned.
  READY=(--wait --timeout 600s)
  [ "$WAIT" = "false" ] && READY=()
  installed=0
  "$HELM" upgrade --install "$RELEASE" "${SOURCE[@]}" \
    --namespace "$NAMESPACE" --create-namespace --reset-values "${VALUES[@]}" "${OWN[@]}" "${EXTRA[@]}" \
    --description "rask fixture: not for production" "${READY[@]}" || installed=$?
  for entry in "${REPARENTED[@]}"; do
    IFS=/ read -r kind obj ns old <<<"$entry"
    NS=()
    [ "$ns" != "-" ] && NS=(--namespace "$ns")
    if ! kubectl annotate "$kind" "$obj" "${NS[@]}" helm.sh/resource-policy=keep --overwrite >/dev/null; then
      echo "!! $name: could not mark $kind/$obj keep, so the old release's next upgrade deletes it" >&2
      [ "$installed" -ne 0 ] || installed=1
    fi
    # The orphaned StatefulSet's revisions carry its old selector, which the new one never adopts.
    if [ "$kind" = "StatefulSet" ]; then
      kubectl delete controllerrevisions "${NS[@]}" -l "$old" --ignore-not-found >/dev/null
    fi
  done
  [ "$installed" -eq 0 ] || exit "$installed"
  # The mark says everything in the namespace is throwaway, so a namespace shared with rask does not get it.
  if [ "$SHARED_NAMESPACE" != "true" ]; then
    kubectl label namespace "$NAMESPACE" "$MARK" --overwrite >/dev/null
  fi
done
