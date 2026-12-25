#!/usr/bin/env bash
# The steps of `dagger call backup-restore`, on the cluster KUBECONFIG names with this tree installed. `rask-dex` and
# `rask-rustfs` must resolve to the fixtures' Dex and store. WORK is the directory the steps share.
#
#   seed     make an estate through the catalog's doors, and keep the maintenance audit that follows
#   backup   open the read-only window, back the estate up, probe a restore over a kept bucket, close the window
#   after    make writes the restore must undo
#   destroy  open the window, then replace the Postgres and the object store with empty ones
#   restore  restore the backup, then close the window, which rolls every pod
#   verify   compare the estate and the audit with the seed's, write to it, and find no ERROR in a restored pod's log
#
# `backup after destroy restore` must run in one call: the lane mounts BACKUP for that call alone, so no layer the engine
# keeps holds the backup.
set -euo pipefail
cd "$(dirname "$0")/.."

RELEASE="${RELEASE:-rask}"
WORK="${WORK:?name the directory the steps share}"
SEED=(uv run --no-sync python tests/e2e-py/upgrade_from_previous.py)
CLIENT=(uv run --no-sync python tests/e2e-py/backup_restore.py)
DEX=http://rask-dex:5556/dex
CATALOG_COMPONENT=app.kubernetes.io/component=catalog
ROWS_COMPONENT=app.kubernetes.io/component=catalog-rows
MAINTENANCE_COMPONENT=app.kubernetes.io/component=maintenance-worker
BACKUP="$WORK/backup"
export LANCE_E2E_CREDENTIALS="$WORK/credentials"

# shellcheck source=scripts/lane_steps.sh
. scripts/lane_steps.sh
trap stop_forwards EXIT

# window true|false: upgrade the release with `readOnlyWindow` set, and return once every catalog and maintenance pod of
# the old template is gone.
window() {
  local t0
  t0="$(date +%s)"
  # shellcheck source=scripts/stack_values.sh
  . scripts/stack_values.sh
  if ! scripts/helm.sh upgrade --install "$RELEASE" ./chart --wait --wait-for-jobs --timeout 15m --reset-values "${HELM_SET[@]}" \
    --set console.enabled=false -f "$WORK/lane-values.yaml" --set "readOnlyWindow=$1" >"$WORK/helm-window.log" 2>&1; then
    echo "!! helm upgrade with readOnlyWindow=$1 failed:" >&2
    cat "$WORK/helm-window.log" >&2
    kubectl get pods -o wide >&2 || true
    return 1
  fi
  settled "$RELEASE-catalog" "$CATALOG_COMPONENT"
  settled "$RELEASE-catalog-rows" "$ROWS_COMPONENT"
  settled "$RELEASE-maintenance-worker" "$MAINTENANCE_COMPONENT"
  echo "==> readOnlyWindow=$1 rolled out in $(since "$t0") s"
}

# settled <deployment> <component selector>: wait until <deployment> has rolled out and no pod of an older template runs.
# Closing the window scales an older ReplicaSet up again, so the newest ReplicaSet is not always the current one.
settled() {
  local deploy="$1" current waited=0
  shift
  kubectl rollout status "deploy/$deploy" --timeout=300s >/dev/null
  current="$(kubectl get rs -l "$1" -o jsonpath='{range .items[?(@.spec.replicas>0)]}{.metadata.labels.pod-template-hash}{"\n"}{end}')"
  [ "$(printf '%s\n' "$current" | sed '/^$/d' | wc -l)" -eq 1 ] || { echo "!! $deploy has more than one ReplicaSet scaled up after its rollout: $current" >&2; return 1; }
  until [ -z "$(kubectl get pods -l "$1" -o jsonpath="{range .items[?(@.metadata.labels.pod-template-hash!=\"$current\")]}{.metadata.name}{\"\n\"}{end}")" ]; do
    [ "$waited" -lt 300 ] || { echo "!! pods of $deploy from an older template still run 300 s after the rollout:" >&2; kubectl get pods -l "$1" -o wide >&2; return 1; }
    sleep 2
    waited=$((waited + 2))
  done
}

pods() { kubectl get pods -l "$1" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'; }

seed() {
  local t0 after
  t0="$(date +%s)"
  mkdir -p "$LANCE_E2E_CREDENTIALS"
  chmod 0700 "$LANCE_E2E_CREDENTIALS"
  (umask 077 && kubectl get cm "$RELEASE-dex" -o jsonpath='{.data.config\.yaml}' | sed -n 's/^ *secret: *//p' | head -1 >"$LANCE_E2E_CREDENTIALS/dex-secret")
  [ -s "$LANCE_E2E_CREDENTIALS/dex-secret" ] || { echo "!! the Dex fixture declares no client secret" >&2; return 1; }
  forward 12333 "svc/$RELEASE-catalog"
  "${SEED[@]}" seed --dex "$DEX" --catalog http://localhost:12333 --record "$WORK/seeded.json"
  stop_forwards
  echo "==> seeded in $(since "$t0") s"
  after="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  audit_line "$MAINTENANCE_COMPONENT" "$after" "$WORK/audit-before.log"
  echo "==> the audit after the seed: $(grep -oE '(reconcile_clean|reconcile_drift) total=[0-9]+' "$WORK/audit-before.log")"
}

backup() {
  local t0
  window true
  t0="$(date +%s)"
  scripts/estate_backup.sh backup "$BACKUP"
  echo "==> backed up in $(since "$t0") s"
  # estate_backup.sh runs only inside the window.
  overwritten
  window false
}

after() {
  local t0
  t0="$(date +%s)"
  forward 12333 "svc/$RELEASE-catalog"
  "${CLIENT[@]}" after --dex "$DEX" --catalog http://localhost:12333 --record "$WORK/seeded.json" --after "$WORK/after.json"
  stop_forwards
  echo "==> wrote after the backup in $(since "$t0") s"
}

# overwritten: a restore refuses a bucket that holds anything, and with RESTORE_REPLACE=1 reverts an object rewritten
# since the backup at the same size, its tags too. It uses a bucket of its own and removes it after.
overwritten() {
  local probe=restore-probe dir="$WORK/probe" store=(scripts/estate_backup.sh store)
  printf aaaa >"$WORK/probe-a"
  printf bbbb >"$WORK/probe-b"
  "${store[@]}" create-bucket --bucket "$probe" >/dev/null
  "${store[@]}" put-object --bucket "$probe" --key k --body "$WORK/probe-a" --tagging t=1 >/dev/null
  BUCKETS="$probe" scripts/estate_backup.sh backup-store "$dir"
  "${store[@]}" put-object --bucket "$probe" --key k --body "$WORK/probe-b" >/dev/null
  if BUCKETS="$probe" scripts/estate_backup.sh restore-store "$dir" 2>"$WORK/probe.err"; then
    echo "!! the restore wrote into $probe, which held an object, unasked" >&2
    return 1
  fi
  grep -q "refusing to restore over them" "$WORK/probe.err" || { cat "$WORK/probe.err" >&2; return 1; }
  RESTORE_REPLACE=1 BUCKETS="$probe" scripts/estate_backup.sh restore-store "$dir"
  "${store[@]}" get-object --bucket "$probe" --key k "$WORK/probe-read" >/dev/null
  cmp -s "$WORK/probe-a" "$WORK/probe-read" || { echo "!! the restore left k as $(cat "$WORK/probe-read"), not aaaa" >&2; return 1; }
  [ "$("${store[@]}" get-object-tagging --bucket "$probe" --key k --query 'TagSet[0].Value' --output text)" = 1 ] ||
    { echo "!! the restore did not put k's tag t=1 back" >&2; return 1; }
  "${store[@]}" delete-object --bucket "$probe" --key k >/dev/null
  "${store[@]}" delete-bucket --bucket "$probe"
  rm -rf "${dir:?}" "${WORK:?}"/probe-*
  echo "==> a restore over a kept bucket refused it until told to replace, then reverted k (same size) to aaaa with its tag"
}

destroy() {
  local t0 fixture
  window true
  t0="$(date +%s)"
  for fixture in postgres rustfs; do
    scripts/helm.sh uninstall "$fixture" --wait --timeout 5m
  done
  kubectl delete pvc "data-$RELEASE-postgres-0" "data-$RELEASE-rustfs-0" --wait --timeout=300s
  scripts/fixtures.sh postgres rustfs
  kubectl rollout status "statefulset/$RELEASE-postgres" --timeout=600s
  kubectl rollout status "statefulset/$RELEASE-rustfs" --timeout=600s
  kubectl wait --for=condition=Complete job -l app.kubernetes.io/component=postgres-provision --timeout=600s
  local tables buckets bucket objects=0 held
  tables="$(kubectl exec "$RELEASE-postgres-0" -- psql --username lance --dbname catalog -Atc "SELECT count(*) FROM pg_tables WHERE schemaname = 'rask'")"
  # The running estate may have made a bucket again on the new store, so objects are counted, not buckets.
  buckets="$(scripts/estate_backup.sh buckets)"
  for bucket in $buckets; do
    # shellcheck disable=SC2016 # a JMESPath literal, read by aws and not by the shell
    held="$(scripts/estate_backup.sh store list-objects-v2 --bucket "$bucket" --query 'length(Contents || `[]`)' --output text)"
    objects=$((objects + held))
  done
  [ "$tables" -eq 0 ] && [ "$objects" -eq 0 ] ||
    { echo "!! the replaced stores are not empty: $tables tables in schema rask, $objects objects in buckets: $buckets" >&2; return 1; }
  echo "==> the Postgres server and the object store replaced, empty (no table in schema rask, no object; buckets: ${buckets:-none}), in $(since "$t0") s"
}

restore() {
  local t0
  t0="$(date +%s)"
  scripts/estate_backup.sh restore "$BACKUP"
  rm -rf "${BACKUP:?}"/*
  echo "==> restored in $(since "$t0") s; the backup deleted"
  date -u +%Y-%m-%dT%H:%M:%SZ >"$WORK/rolled-at"
  window false
  date -u +%Y-%m-%dT%H:%M:%SZ >"$WORK/restored-at"
}

verify() {
  local t0
  t0="$(date +%s)"
  kubectl get cm "$RELEASE-catalog-declaration" -o jsonpath='{.data.declaration\.json}' >"$WORK/declaration.json"
  forward 12333 "svc/$RELEASE-catalog"
  "${CLIENT[@]}" verify --dex "$DEX" --catalog http://localhost:12333 --record "$WORK/seeded.json" --after "$WORK/after.json" \
    --declaration "$WORK/declaration.json"
  stop_forwards
  audit_line "$MAINTENANCE_COMPONENT" "$(cat "$WORK/restored-at")" "$WORK/audit-after.log"
  "${CLIENT[@]}" audits --before "$WORK/audit-before.log" --after "$WORK/audit-after.log"
  # shellcheck disable=SC2046 # one pod name per word
  held_errors "$(cat "$WORK/rolled-at")" $(pods "$CATALOG_COMPONENT") $(pods "$ROWS_COMPONENT") $(pods "$MAINTENANCE_COMPONENT")
  echo "==> no restored pod logged an error"
  echo "==> verified in $(since "$t0") s"
}

usage() { echo "usage: $0 <step>... (seed, backup, after, destroy, restore, verify, in that order)" >&2; exit 2; }
[ "$#" -gt 0 ] || usage
for step in "$@"; do
  case "$step" in
    seed | backup | after | destroy | restore | verify) ;;
    *) usage ;;
  esac
done
for step in "$@"; do "$step"; done
