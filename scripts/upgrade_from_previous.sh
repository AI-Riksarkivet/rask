#!/usr/bin/env bash
# The upgrade lane's steps on the cluster KUBECONFIG names, once the previous release is installed there
# (`dagger call upgrade-from-previous`, .dagger/upgrade_from_previous.go; ADR 0230 § 11). Run from this tree's root, with
# `rask-dex` and `rask-rustfs` resolving to the fixtures' Dex and store, as a token's issuer and a vended endpoint name
# them. WORK is the directory the steps share: the seed's record, the credentials directory, the audit lines.
#
#   seed     the previous release's doors make the estate (tests/e2e-py/upgrade_from_previous.py seed), then one audit
#            the previous maintenance image runs after it is kept
#   upgrade  this tree's chart and image, as `make k3s-up` upgrades the release; the maintenance worker's rollout is
#            paused before it and the catalog's as soon as its new ReplicaSet exists, so the previous release's two
#            catalog pods keep serving beside one new pod and its maintenance pods run alone; once the migration Job has
#            run and the new pod is Ready, one catalog pod of each image is addressed on its own (`both`), one audit by
#            an old maintenance pod is kept, and every held pod's log since the Job must hold no error; then both
#            rollouts resume and complete
#   verify   through a new pod alone: the estate as both pods left it, the trashed table undropped, the declared estate
#            tuples; then the old maintenance image's audit during the hold and this tree's after it are each compared
#            with the one after the seed
#
# Each step fails with the item that differs named, and prints how long its parts took.
set -euo pipefail
cd "$(dirname "$0")/.."

RELEASE="${RELEASE:-rask}"
WORK="${WORK:?name the directory the steps share}"
CLIENT=(uv run --no-sync python tests/e2e-py/upgrade_from_previous.py)
PYTHON=(uv run --no-sync python)
DEX=http://rask-dex:5556/dex
CATALOG_COMPONENT=app.kubernetes.io/component=catalog
MAINTENANCE_COMPONENT=app.kubernetes.io/component=maintenance-worker
# The catalog image's tag the previous release runs, and this tree's (.dagger/upgrade_from_previous.go pushes both).
PREVIOUS_IMAGE="lance-rest-catalog:previous"
NEW_IMAGE="lance-rest-catalog:dev"
# What a held pod must not log: an error, at the services' format (`lakehouse.process.log_handler`) or uvicorn's, and
# every report that a change was made with a record of it missing, at any level (both trees log the same six names).
HELD_ERROR=' (ERROR|CRITICAL) |^(ERROR|CRITICAL):| — (event_not_owed|provenance_not_recorded|event_owed_not_marked|rename_undoing_not_recorded|trash_refusal_not_recorded|drift_metric_not_recorded)( |$)'
export LANCE_E2E_CREDENTIALS="$WORK/credentials"

FORWARDS=()
stop_forwards() {
  for pid in "${FORWARDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  FORWARDS=()
}
# The upgrade's helm, run in the background while the hold lasts, and its output.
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

# forward <local port> <target>: kubectl port-forward to <target>'s 2333 on localhost:<port>, once it listens.
forward() {
  local log="$WORK/forward-$1.log"
  rm -f "$log"
  kubectl port-forward "$2" "$1:2333" >"$log" 2>&1 &
  FORWARDS+=("$!")
  for _ in $(seq 1 60); do
    grep -q '^Forwarding from' "$log" && return 0
    sleep 1
  done
  echo "!! kubectl port-forward to $2 never listened on localhost:$1:" >&2
  cat "$log" >&2
  return 1
}

# since <seconds since the epoch>: seconds since then.
since() { echo $(($(date +%s) - $1)); }

# audit_line <selector> <RFC 3339 time> <file>: wait for the first audit report a maintenance pod <selector> picks logs
# after <time>, into <file>.
audit_line() {
  local selector="$1" after="$2" file="$3" started
  started="$(date +%s)"
  while :; do
    kubectl logs -l "$selector" --since-time="$after" --tail=-1 --max-log-requests=8 >"$WORK/maintenance.log" 2>&1 || true
    grep -E ' (reconcile_clean|reconcile_drift) total=' "$WORK/maintenance.log" | head -1 >"$file" || true
    [ -s "$file" ] && return 0
    [ "$(since "$started")" -lt 300 ] || { echo "!! no audit reported by $selector in 300 s after $after:" >&2; tail -40 "$WORK/maintenance.log" >&2; return 1; }
    sleep 5
  done
}

# serving_rs <component selector>: the one ReplicaSet of <component> with Ready pods.
serving_rs() {
  local found
  found="$(kubectl get rs -l "$1" -o jsonpath='{range .items[?(@.status.readyReplicas>0)]}{.metadata.name}{"\n"}{end}')"
  [ "$(wc -w <<<"$found")" -eq 1 ] || { echo "!! expected one serving ReplicaSet of $1 before the upgrade, found: $found" >&2; return 1; }
  echo "$found"
}

# rs_selector <component selector> <ReplicaSet>: the selector of <ReplicaSet>'s pods.
rs_selector() { echo "$1,pod-template-hash=$(kubectl get rs "$2" -o jsonpath='{.metadata.labels.pod-template-hash}')"; }

# held <component selector> <ReplicaSet>: each of <ReplicaSet>'s pods, one line each: its name, uid, image, each
# container's restart count, and its Ready condition. Two snapshots that are equal saw the same pods, never restarted.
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

# held_errors <RFC 3339 time> <pod>...: fail when a pod logged a HELD_ERROR line since <time>, printing each such line
# and, of the traceback that follows it, the lines that name an exception (unindented, so the frames are left out, and
# not the driver's bracketed statement and parameters, which carry the failing request's values).
held_errors() {
  local after="$1" pod found=0
  shift
  for pod in "$@"; do
    if ! kubectl logs "$pod" --all-containers --since-time="$after" --tail=-1 >"$WORK/held-$pod.log" 2>&1; then
      echo "!! $pod's log could not be read:" >&2; cat "$WORK/held-$pod.log" >&2; found=1; continue
    fi
    if grep -qE "$HELD_ERROR" "$WORK/held-$pod.log"; then
      echo "!! $pod logged an error while it was held:" >&2
      awk -v held="$HELD_ERROR" '
        $0 ~ held { print; following = 1; next }
        /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9] / || /^(INFO|WARNING|DEBUG):/ { following = 0 }
        following && /^[^ \t[(]/ && !/^(Traceback|The above exception|During handling)/ { print "    " $0 }
      ' "$WORK/held-$pod.log" | head -80 >&2
      found=1
    fi
  done
  return "$found"
}

seed() {
  local t0 after
  t0="$(date +%s)"
  mkdir -p "$LANCE_E2E_CREDENTIALS"
  chmod 0700 "$LANCE_E2E_CREDENTIALS"
  # The live lanes' confidential sign-in client, read off the deployed Dex as scripts/e2e_live.sh reads it; never printed.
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
  # The migration Job is named by the release's revision (rask.bootstrapRev): the one this upgrade makes.
  revision="$(scripts/helm.sh status "$RELEASE" -o json | "${PYTHON[@]}" -c 'import json, sys; print(json.load(sys.stdin)["version"] + 1)')"
  job="$RELEASE-catalog-migrate-r$revision"

  # THE MAINTENANCE HOLD. The audit is a work-queue firing one replica takes, so a new maintenance pod beside the old ones
  # could take every firing; paused before the upgrade, the Deployment makes no new ReplicaSet at all, so until it
  # resumes only the previous image's pods run, on the schema the Job applies. A live `spec.paused` the chart does not
  # render survives the upgrade's three-way merge, and Helm's wait counts a paused Deployment ready.
  kubectl rollout pause "deploy/$RELEASE-maintenance-worker"

  # As `make k3s-up` upgrades the release: git's values only (--reset-values), waiting for every workload and Job.
  # `--take-ownership` is left out: it adopts objects another release made, which an install from empty has none of, and
  # the pinned Helm (3.16) predates it.
  # shellcheck source=scripts/stack_values.sh
  . scripts/stack_values.sh
  HELM_LOG="$WORK/helm-upgrade.log"
  scripts/helm.sh upgrade --install "$RELEASE" ./chart --wait --wait-for-jobs --timeout 20m --reset-values "${HELM_SET[@]}" \
    --set console.enabled=false -f "$WORK/lane-values.yaml" >"$HELM_LOG" 2>&1 &
  HELM_PID=$!

  # THE CATALOG HOLD. The new ReplicaSet starts at one pod (2 replicas, maxSurge 25 %, maxUnavailable 0), and its pod
  # cannot be Ready before the migration Job has applied this tree's revisions (its `schema` init container waits for
  # them), so a pause taken once that ReplicaSet exists leaves the controller nothing to do: the old ReplicaSet keeps its
  # two pods, because none may go before a new one is available, and the paused controller adds none.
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
  # The Job prints one line, the revision it reached or the database's refusal in its own words, never a statement, its
  # parameters or a credential (catalog.schema.main); an unexpected exception's traceback carries no DSN either, since
  # the migrator's credential is a file the secret store's session reads, not an environment value.
  if [[ " $state " =~ \ Failed\  ]]; then
    echo "!! the migration Job $job failed:" >&2
    kubectl logs "job/$job" --all-containers --tail=200 >&2 || true
    return 1
  fi
  job_done="$(kubectl get job "$job" -o jsonpath='{.status.completionTime}')"
  echo "==> the migration Job completed $(since "$t0") s into the upgrade: $(kubectl logs "job/$job" --tail=1)"
  kubectl wait --for=condition=Ready pod -l "$(rs_selector "$CATALOG_COMPONENT" "$new_rs")" --timeout=600s

  now="$(held "$CATALOG_COMPONENT" "$old_rs")"
  same_hold "the previous release's catalog pods" "$held_before" "$now" || return 1
  if [ -n "$(kubectl get rs -l "$MAINTENANCE_COMPONENT" -o jsonpath='{range .items[*]}{.spec.template.spec.containers[*].image}{"\n"}{end}' | grep -x "$NEW_IMAGE")" ]; then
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
    # One audit by the previous maintenance image on the upgraded schema, compared at verify.
    if audit_line "$(rs_selector "$MAINTENANCE_COMPONENT" "$old_mrs")" "$job_done" "$WORK/audit-during.log"; then
      echo "==> the previous maintenance image's audit on the new schema: $(grep -oE '(reconcile_clean|reconcile_drift) total=[0-9]+' "$WORK/audit-during.log")"
    else
      failed=1
    fi
  fi
  # Whatever the step found, every held pod's log since the Job is read: an old pod's write can answer 2xx while the
  # record it owes (its event, its provenance) was refused and only logged.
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
  kubectl rollout status "deploy/$RELEASE-maintenance-worker" --timeout=600s
  # A completed rollout still counts the old pods draining (Terminating) until their grace period ends; the audit read
  # after the upgrade must be this tree's maintenance image's.
  kubectl wait --for=delete pod -l "$(rs_selector "$CATALOG_COMPONENT" "$old_rs")" --timeout=300s
  kubectl wait --for=delete pod -l "$(rs_selector "$MAINTENANCE_COMPONENT" "$old_mrs")" --timeout=300s
  local component
  for component in "$CATALOG_COMPONENT" "$MAINTENANCE_COMPONENT"; do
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
