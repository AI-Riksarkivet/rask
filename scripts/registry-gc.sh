#!/usr/bin/env bash
# Free space in the development registry: delete old images, then sweep their blobs. Every rebuild pushes a new tag, and
# nothing else removes the old ones.
#
# scripts/registry_gc_plan.py keeps every image a workload or `deploy/values-live-pins.yaml` names, and the newest KEEP of
# the rest in each repository.
set -euo pipefail

REG="${RASK_REGISTRY:-localhost:5000}"
KEEP="${RASK_REGISTRY_KEEP:-2}"
REGISTRY_NAMESPACE="${RASK_REGISTRY_NAMESPACE:-dev-registry}"
PINS="${RASK_REGISTRY_PINS:-deploy/values-live-pins.yaml}"
KUBECONFIG_PATH="${KUBECONFIG:-$HOME/.kube/k3s.yaml}"
# Another cluster's kubeconfig would protect that cluster's images and delete the ones in use here.
EXPECT_CONTEXT="${RASK_EXPECT_CONTEXT:-default}"

actual="$(KUBECONFIG="$KUBECONFIG_PATH" kubectl config current-context 2>/dev/null || echo '<none>')"
if [[ "$actual" != "$EXPECT_CONTEXT" ]]; then
  echo "!! refusing to reclaim: kubectl's context is '$actual', not '$EXPECT_CONTEXT' (KUBECONFIG=$KUBECONFIG_PATH)" >&2
  exit 1
fi

# Controllers are read too, because one whose pods are gone for now needs its image again. A failed read stops here: an
# empty list would protect nothing.
in_use=$(KUBECONFIG="$KUBECONFIG_PATH" kubectl get pods,deployments,statefulsets,daemonsets,cronjobs,jobs -A \
  -o jsonpath='{range .items[*]}{range .spec.containers[*]}{.image}{"\n"}{end}{range .spec.initContainers[*]}{.image}{"\n"}{end}{range .spec.template.spec.containers[*]}{.image}{"\n"}{end}{range .spec.template.spec.initContainers[*]}{.image}{"\n"}{end}{end}') \
  || { echo "!! could not read the images the cluster runs; nothing is reclaimed" >&2; exit 1; }

# A dry run prints what it would keep and delete.
dry_run=()
[[ -z "${RASK_REGISTRY_DRY_RUN:-}" ]] || dry_run=(--dry-run)
uv run --no-sync python scripts/registry_gc_plan.py --registry "$REG" --keep "$KEEP" --pins "$PINS" "${dry_run[@]}" <<<"$in_use"
[[ ${#dry_run[@]} -eq 0 ]] || exit 0

echo ">> sweeping blobs"
KUBECONFIG="$KUBECONFIG_PATH" kubectl -n "$REGISTRY_NAMESPACE" exec deploy/rask-registry -- registry garbage-collect --delete-untagged /etc/docker/registry/config.yml 2>&1 | tail -3
echo ">> registry now $(KUBECONFIG="$KUBECONFIG_PATH" kubectl -n "$REGISTRY_NAMESPACE" exec deploy/rask-registry -- du -sh /var/lib/registry 2>/dev/null | cut -f1)"
