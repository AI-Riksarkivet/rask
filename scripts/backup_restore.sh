#!/usr/bin/env bash
# The backup-and-restore lane's steps on the cluster KUBECONFIG names, once this tree is installed there
# (`dagger call backup-restore`, .dagger/backup_restore.go; docs/runbooks/RUNBOOK-restore.md). Run from this tree's
# root, with `rask-dex` and `rask-rustfs` resolving to the fixtures' Dex and store, as a token's issuer and a vended
# endpoint name them. WORK is the directory the steps share: the seed's record, the backup, the audit lines.
#
#   seed     the catalog's doors make the upgrade lane's estate (tests/e2e-py/upgrade_from_previous.py seed), and one
#            audit maintenance runs after it is kept
#   backup   the read-only window opened through the release, the estate backed up as the runbook does it
#            (scripts/estate_backup.sh backup), a restore over a kept bucket probed inside the same window, the window
#            closed
#   after    writes of every kind the restore must undo (tests/e2e-py/backup_restore.py after)
#   destroy  the window opened, then the platform's Postgres and object store uninstalled with their volumes and
#            installed again empty, as a platform replaces a lost server and store
#   restore  the runbook's restore (scripts/estate_backup.sh restore), then the window closed through the release, which
#            rolls every pod onto the restored stores
#   verify   the estate read as the seed recorded it, then written to (tests/e2e-py/backup_restore.py verify); the audit
#            after the restore compared with the one before the backup; no ERROR in any log the restored pods wrote
#
# Steps run in the order given. The backup lives in BACKUP, which the lane mounts for the one run of `backup after
# destroy restore` alone, so the dumps and copies are in no layer the engine keeps; the restore deletes them once it
# has read them back. Each step fails with the item that differs named, and prints how long its parts took.
set -euo pipefail
cd "$(dirname "$0")/.."

RELEASE="${RELEASE:-rask}"
WORK="${WORK:?name the directory the steps share}"
SEED=(uv run --no-sync python tests/e2e-py/upgrade_from_previous.py)
CLIENT=(uv run --no-sync python tests/e2e-py/backup_restore.py)
DEX=http://rask-dex:5556/dex
CATALOG_COMPONENT=app.kubernetes.io/component=catalog
MAINTENANCE_COMPONENT=app.kubernetes.io/component=maintenance-worker
BACKUP="$WORK/backup"
export LANCE_E2E_CREDENTIALS="$WORK/credentials"

# shellcheck source=scripts/lane_steps.sh
. scripts/lane_steps.sh
trap stop_forwards EXIT

# window true|false: open or close the read-only window as git would, by upgrading the release with every value it was
# installed with and `readOnlyWindow` set; returns once every catalog and maintenance pod runs the new template and the
# ones it replaced are gone.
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
  settled "$RELEASE-maintenance-worker" "$MAINTENANCE_COMPONENT"
  echo "==> readOnlyWindow=$1 rolled out in $(since "$t0") s"
}

# settled <deployment> <component selector>: wait until <deployment> has rolled out and every pod of it belongs to the
# ReplicaSet that rollout left scaled up. Closing the window returns the template to one an older ReplicaSet already
# carries, which the Deployment scales up again, so the newest ReplicaSet is not always the current one.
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

# pods <component selector>: the names of <component>'s pods.
pods() { kubectl get pods -l "$1" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}'; }

seed() {
  local t0 after
  t0="$(date +%s)"
  mkdir -p "$LANCE_E2E_CREDENTIALS"
  chmod 0700 "$LANCE_E2E_CREDENTIALS"
  # The live lanes' confidential sign-in client, read off the deployed Dex as scripts/e2e_live.sh reads it; never printed.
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
  echo "==> backed up in $(since "$t0") s; $(control_records "$BACKUP/store/$(control_bucket).listing") control-root records among the objects"
  # Every step of the script runs only inside the window, its probe's too.
  overwritten
  window false
}

# control_bucket: the bucket the catalog's control root is (LANCE_REST_ROOT, `s3://<objectStore.bucket>`).
control_bucket() {
  kubectl get deploy "$RELEASE-catalog" -o jsonpath='{.spec.template.spec.containers[*].env[?(@.name=="LANCE_REST_ROOT")].value}' | sed -E 's#^s3://([^/]+).*#\1#'
}

# control_records <listing>: how many of <listing>'s objects are control-root records (the prefixes a control-root
# backup copies, `lakehouse.records.control_prefixes.RECORD_PREFIXES`).
control_records() {
  local prefixes
  prefixes="$(uv run --no-sync python -c 'from lakehouse.records.control_prefixes import RECORD_PREFIXES; print("|".join(sorted(RECORD_PREFIXES)))')"
  grep -cE "^($prefixes)/" "$1" || true
}

after() {
  local t0
  t0="$(date +%s)"
  forward 12333 "svc/$RELEASE-catalog"
  "${CLIENT[@]}" after --dex "$DEX" --catalog http://localhost:12333 --record "$WORK/seeded.json" --after "$WORK/after.json"
  stop_forwards
  echo "==> wrote after the backup in $(since "$t0") s"
}

# overwritten: a restore over a store that kept its buckets reverts an object rewritten after the backup with the same
# size, and its tags: a bucket of its own on the live store, inside the backup's window and after its credential wait,
# backed up with `k` = aaaa tagged t=1, then `k` rewritten as bbbb untagged. The restore refuses the bucket while it holds anything, and with RESTORE_REPLACE=1 reads back aaaa
# tagged t=1. The bucket is removed after, so the estate's audits never see it.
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
  # A bucket the running estate makes again on the new store before the restore (it names it here) is empty: what the
  # restore must find is a store that holds no object.
  buckets="$(scripts/estate_backup.sh buckets)"
  for bucket in $buckets; do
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
  # Every pod the window's close started, from its start: the catalog's boot on the restored stores, and each
  # maintenance pass since.
  # shellcheck disable=SC2046 # one pod name per word
  held_errors "$(cat "$WORK/rolled-at")" $(pods "$CATALOG_COMPONENT") $(pods "$MAINTENANCE_COMPONENT")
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
