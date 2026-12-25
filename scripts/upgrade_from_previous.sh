#!/usr/bin/env bash
# Upgrade the previous release to this tree's chart and image, and check that both images work against the migrated
# database at once. `dagger call upgrade-from-previous` installs the previous release and runs these steps in order. The
# host must resolve `rask-dex` and `rask-rustfs`, which tokens and vended credentials name. WORK is a directory the steps
# share.
#
#   seed     fill the estate through the previous release's doors and keep one maintenance audit of it
#   upgrade  upgrade with both rollouts held, so the previous catalog pods serve beside one new pod and the previous
#            maintenance pods run alone. Both catalog images must serve and read each other's writes, and no held pod may
#            log an error. Then the rollouts complete.
#   verify   check the estate through the new pods, and compare the audits during and after the upgrade with the seed's
set -euo pipefail
cd "$(dirname "$0")/.."

RELEASE="${RELEASE:-rask}"
WORK="${WORK:?name the directory the steps share}"
CLIENT=(uv run --no-sync python tests/e2e-py/upgrade_from_previous.py)
PYTHON=(uv run --no-sync python)
DEX=http://rask-dex:5556/dex
CATALOG_COMPONENT=app.kubernetes.io/component=catalog
ROWS_COMPONENT=app.kubernetes.io/component=catalog-rows
MAINTENANCE_COMPONENT=app.kubernetes.io/component=maintenance-worker
# .dagger/upgrade_from_previous.go pushes both.
PREVIOUS_IMAGE="lance-rest-catalog:previous"
NEW_IMAGE="lance-rest-catalog:dev"
export LANCE_E2E_CREDENTIALS="$WORK/credentials"

# shellcheck source=scripts/lane_steps.sh
. scripts/lane_steps.sh

# helm runs in the background while the rollouts are held.
HELM_PID=""
HELM_LOG=""
on_exit() {
  local rc=$?
  stop_forwards
  if [ -n "$HELM_PID" ] && kill -0 "$HELM_PID" 2>/dev/null; then
    kill "$HELM_PID" 2>/dev/null || true
    wait "$HELM_PID" 2>/dev/null || true
  fi
  if [ "$rc" -ne 0 ] && [ -n "$HELM_LOG" ] && [ -s "$HELM_LOG" ]; then
    echo "!! helm upgrade's output:" >&2
    cat "$HELM_LOG" >&2
  fi
}
trap on_exit EXIT

# serving_rs <component selector>: the one ReplicaSet of <component> with Ready pods.
serving_rs() {
  local found
  found="$(kubectl get rs -l "$1" -o jsonpath='{range .items[?(@.status.readyReplicas>0)]}{.metadata.name}{"\n"}{end}')"
  [ "$(wc -w <<<"$found")" -eq 1 ] || { echo "!! expected one serving ReplicaSet of $1 before the upgrade, found: $found" >&2; return 1; }
  echo "$found"
}

# rs_selector <component selector> <ReplicaSet>: the selector of <ReplicaSet>'s pods.
rs_selector() { echo "$1,pod-template-hash=$(kubectl get rs "$2" -o jsonpath='{.metadata.labels.pod-template-hash}')"; }

# held <component selector> <ReplicaSet>: one line for each of <ReplicaSet>'s pods, with its name, uid, image, restart
# counts and Ready condition. Equal snapshots mean the same pods, never restarted.
held() {
  kubectl get pods -l "$(rs_selector "$1" "$2")" \
    -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.uid} {.spec.containers[0].image} {range .status.containerStatuses[*]}{.name}={.restartCount},{end} {.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' \
    | sort
}

# same_hold <what> <before> <now>: fail, showing both, unless the snapshots <before> and <now> are equal.
same_hold() {
  [ "$2" = "$3" ] && return 0
  echo "!! the hold missed: $1 changed (a pod replaced, restarted or gone unready)" >&2
  echo "before:" >&2; echo "$2" >&2; echo "now:" >&2; echo "$3" >&2
  return 1
}

seed() {
  local t0 after
  t0="$(date +%s)"
  mkdir -p "$LANCE_E2E_CREDENTIALS"
  chmod 0700 "$LANCE_E2E_CREDENTIALS"
  (umask 077 && kubectl get cm "$RELEASE-dex" -o jsonpath='{.data.config\.yaml}' | sed -n 's/^ *secret: *//p' | head -1 >"$LANCE_E2E_CREDENTIALS/dex-secret")
  [ -s "$LANCE_E2E_CREDENTIALS/dex-secret" ] || { echo "!! the Dex fixture declares no client secret" >&2; return 1; }
  forward 12333 "svc/$RELEASE-catalog"
  "${CLIENT[@]}" seed --dex "$DEX" --catalog http://localhost:12333 --record "$WORK/seeded.json"
  stop_forwards
  echo "==> seeded in $(since "$t0") s"
  after="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  audit_line "$MAINTENANCE_COMPONENT" "$after" "$WORK/audit-before.log"
  echo "==> the previous maintenance image's audit after the seed: $(grep -oE '(reconcile_clean|reconcile_drift) total=[0-9]+' "$WORK/audit-before.log")"
}

upgrade() {
  local t0 revision old_rs new_rs old_mrs held_before held_mbefore now paused_at job state job_done rc old_pods old_mpods
  t0="$(date +%s)"
  old_rs="$(serving_rs "$CATALOG_COMPONENT")"
  old_mrs="$(serving_rs "$MAINTENANCE_COMPONENT")"
  held_before="$(held "$CATALOG_COMPONENT" "$old_rs")"
  held_mbefore="$(held "$MAINTENANCE_COMPONENT" "$old_mrs")"
  [ "$(grep -c ' True$' <<<"$held_before")" -eq 2 ] || { echo "!! the previous release serves on $(grep -c ' True$' <<<"$held_before") Ready catalog pods, not 2:" >&2; echo "$held_before" >&2; return 1; }
  [ "$(grep -c ' True$' <<<"$held_mbefore")" -ge 1 ] || { echo "!! the previous release runs no Ready maintenance pod:" >&2; echo "$held_mbefore" >&2; return 1; }
  if awk -v img="$PREVIOUS_IMAGE" '$3 != img {bad = 1} END {exit !bad}' <<<"$held_before"$'\n'"$held_mbefore"; then
    echo "!! a pod of the previous release runs another image than $PREVIOUS_IMAGE:" >&2; echo "$held_before"$'\n'"$held_mbefore" >&2; return 1
  fi
  old_pods="$(cut -d' ' -f1 <<<"$held_before")"
  old_mpods="$(cut -d' ' -f1 <<<"$held_mbefore")"
  # The migration Job is named by the revision this upgrade makes (`rask.bootstrapRev`).
  revision="$(scripts/helm.sh status "$RELEASE" -o json | "${PYTHON[@]}" -c 'import json, sys; print(json.load(sys.stdin)["version"] + 1)')"
  job="$RELEASE-catalog-migrate-r$revision"

  # One replica takes each audit from the queue, so a new pod beside the old ones could take them all. Paused before the
  # upgrade, the Deployment makes no new ReplicaSet, and only the previous image's pods run. The pause survives the
  # upgrade, because the chart does not render `spec.paused`, and Helm's wait counts a paused Deployment as ready.
  kubectl rollout pause "deploy/$RELEASE-maintenance-worker"

  # shellcheck source=scripts/stack_values.sh
  . scripts/stack_values.sh
  HELM_LOG="$WORK/helm-upgrade.log"
  scripts/helm.sh upgrade --install "$RELEASE" ./chart --wait --wait-for-jobs --timeout 20m --reset-values "${HELM_SET[@]}" \
    --set console.enabled=false -f "$WORK/lane-values.yaml" >"$HELM_LOG" 2>&1 &
  HELM_PID=$!

  # Pause the catalog's rollout once its new ReplicaSet exists. It then has one new pod (maxSurge 25 % of 2), which cannot
  # be Ready before the migration Job is done, and no old pod may go before that (maxUnavailable 0). So both old pods keep
  # serving beside the new one.
  new_rs=""
  until [ -n "$new_rs" ]; do
    kill -0 "$HELM_PID" 2>/dev/null || { echo "!! helm ended before the catalog's new ReplicaSet appeared" >&2; return 1; }
    new_rs="$(kubectl get rs -l "$CATALOG_COMPONENT" -o jsonpath='{range .items[*]}{.metadata.name} {.spec.template.spec.containers[*].image}{"\n"}{end}' \
      | awk -v img="$NEW_IMAGE" '{for (i = 2; i <= NF; i++) if ($i == img) print $1}')"
    [ -n "$new_rs" ] || sleep 0.2
  done
  kubectl rollout pause "deploy/$RELEASE-catalog"
  paused_at="$(since "$t0")"
  echo "==> the catalog's rollout paused $paused_at s into the upgrade, at its new ReplicaSet $new_rs; the maintenance worker's before it"

  local waited
  waited="$(date +%s)"
  until state="$(kubectl get job "$job" -o jsonpath='{.status.conditions[?(@.status=="True")].type}' 2>/dev/null)" && [[ " $state " =~ \ (Complete|Failed)\  ]]; do
    kill -0 "$HELM_PID" 2>/dev/null || { echo "!! helm ended before the migration Job $job completed" >&2; return 1; }
    [ "$(since "$waited")" -lt 600 ] || { echo "!! the migration Job $job had not completed 600 s after the pause (conditions: ${state:-none})" >&2; return 1; }
    sleep 1
  done
  # The Job's log holds no statement, parameter or credential (catalog.schema.main), so it may be printed.
  if [[ " $state " =~ \ Failed\  ]]; then
    echo "!! the migration Job $job failed:" >&2
    kubectl logs "job/$job" --all-containers --tail=200 >&2 || true
    return 1
  fi
  job_done="$(kubectl get job "$job" -o jsonpath='{.status.completionTime}')"
  echo "==> the migration Job completed $(since "$t0") s into the upgrade: $(kubectl logs "job/$job" --tail=1)"
  kubectl wait --for=condition=Ready pod -l "$(rs_selector "$CATALOG_COMPONENT" "$new_rs")" --timeout=600s
  # The new catalog pod passes the inserts below on to the rows pods.
  kubectl rollout status "deploy/$RELEASE-catalog-rows" --timeout=600s

  now="$(held "$CATALOG_COMPONENT" "$old_rs")"
  same_hold "the previous release's catalog pods" "$held_before" "$now" || return 1
  local rs_images
  rs_images="$(kubectl get rs -l "$MAINTENANCE_COMPONENT" -o jsonpath='{range .items[*]}{.spec.template.spec.containers[*].image}{"\n"}{end}')"
  if grep -qx -- "$NEW_IMAGE" <<<"$rs_images"; then
    echo "!! the paused maintenance worker made a new ReplicaSet" >&2; kubectl get rs -l "$MAINTENANCE_COMPONENT" -o wide >&2; return 1
  fi
  local old_pod new_pod new_held
  old_pod="$(head -1 <<<"$now" | cut -d' ' -f1)"
  new_held="$(held "$CATALOG_COMPONENT" "$new_rs" | awk '$NF == "True"' | head -1)"
  new_pod="$(cut -d' ' -f1 <<<"$new_held")"
  [ "$(cut -d' ' -f3 <<<"$new_held")" = "$NEW_IMAGE" ] || { echo "!! the new catalog pod runs $(cut -d' ' -f3 <<<"$new_held"), not $NEW_IMAGE" >&2; return 1; }
  echo "==> serving side by side: $old_pod ($PREVIOUS_IMAGE) and $new_pod ($NEW_IMAGE); maintenance on $PREVIOUS_IMAGE alone"
  forward 12333 "pod/$old_pod"
  forward 22333 "pod/$new_pod"
  local t1 failed=0
  t1="$(date +%s)"
  "${CLIENT[@]}" both --dex "$DEX" --old http://localhost:12333 --new http://localhost:22333 --record "$WORK/seeded.json" --written "$WORK/written.json" || failed=1
  stop_forwards
  if [ "$failed" -eq 0 ]; then
    echo "==> both images served the record, wrote and read each other's writes in $(since "$t1") s"
    if audit_line "$(rs_selector "$MAINTENANCE_COMPONENT" "$old_mrs")" "$job_done" "$WORK/audit-during.log"; then
      echo "==> the previous maintenance image's audit on the new schema: $(grep -oE '(reconcile_clean|reconcile_drift) total=[0-9]+' "$WORK/audit-during.log")"
    else
      failed=1
    fi
  fi
  # An old pod's write can answer 2xx while its event or provenance was refused and only logged.
  # shellcheck disable=SC2086 # one pod name per word
  held_errors "$job_done" $old_pods "$new_pod" $old_mpods || failed=1
  now="$(held "$CATALOG_COMPONENT" "$old_rs")"
  same_hold "the previous release's catalog pods" "$held_before" "$now" || failed=1
  now="$(held "$MAINTENANCE_COMPONENT" "$old_mrs")"
  same_hold "the previous release's maintenance pods" "$held_mbefore" "$now" || failed=1
  [ "$failed" -eq 0 ] || return 1
  echo "==> no held pod logged an error between the Job's completion and the end of the hold"

  kubectl rollout resume "deploy/$RELEASE-catalog"
  kubectl rollout resume "deploy/$RELEASE-maintenance-worker"
  rc=0
  wait "$HELM_PID" || rc=$?
  HELM_PID=""
  cat "$HELM_LOG"
  [ "$rc" -eq 0 ] || { echo "!! helm upgrade exited $rc" >&2; return "$rc"; }
  HELM_LOG=""
  kubectl rollout status "deploy/$RELEASE-catalog" --timeout=600s
  kubectl rollout status "deploy/$RELEASE-catalog-rows" --timeout=600s
  kubectl rollout status "deploy/$RELEASE-maintenance-worker" --timeout=600s
  # Old pods still run through their grace period after the rollout completes, and could take the next audit.
  kubectl wait --for=delete pod -l "$(rs_selector "$CATALOG_COMPONENT" "$old_rs")" --timeout=300s
  kubectl wait --for=delete pod -l "$(rs_selector "$MAINTENANCE_COMPONENT" "$old_mrs")" --timeout=300s
  local component
  for component in "$CATALOG_COMPONENT" "$ROWS_COMPONENT" "$MAINTENANCE_COMPONENT"; do
    if kubectl get pods -l "$component" -o jsonpath='{range .items[*]}{.spec.containers[0].image}{"\n"}{end}' | grep -vqx "$NEW_IMAGE"; then
      echo "!! a pod of $component still runs another image after the rollout" >&2
      kubectl get pods -l "$component" -o wide >&2
      return 1
    fi
  done
  echo "==> upgraded in $(since "$t0") s"
  date -u +%Y-%m-%dT%H:%M:%SZ >"$WORK/upgraded-at"
}

verify() {
  local t0
  t0="$(date +%s)"
  kubectl get cm "$RELEASE-catalog-declaration" -o jsonpath='{.data.declaration\.json}' >"$WORK/declaration.json"
  forward 12333 "svc/$RELEASE-catalog"
  "${CLIENT[@]}" verify --dex "$DEX" --catalog http://localhost:12333 --record "$WORK/seeded.json" --written "$WORK/written.json" \
    --declaration "$WORK/declaration.json"
  stop_forwards
  audit_line "$MAINTENANCE_COMPONENT" "$(cat "$WORK/upgraded-at")" "$WORK/audit-after.log"
  "${CLIENT[@]}" audits --before "$WORK/audit-before.log" --during "$WORK/audit-during.log" --after "$WORK/audit-after.log"
  echo "==> verified on this tree's pods alone in $(since "$t0") s"
}

case "${1:-}" in
  seed | upgrade | verify) "$1" ;;
  *) echo "usage: $0 seed|upgrade|verify" >&2; exit 2 ;;
esac
