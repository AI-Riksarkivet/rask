#!/usr/bin/env bash
# Back up and restore a release whose Postgres and object store are the development fixtures (deploy/fixtures/postgres,
# deploy/fixtures/rustfs). It refuses any other: a production estate follows docs/runbooks/RUNBOOK-restore.md with the
# platform's own tooling.
#
# A backup is one restore point: OpenFGA's database, the catalog's, and every bucket with its tags and its objects' tags.
#
#   scripts/estate_backup.sh backup  <dir>    the databases, then every bucket and its tags, into the empty <dir>
#   scripts/estate_backup.sh restore <dir>    the databases, then the buckets and their tags, then a new database
#                                             credential for every consumer, then the store's event configuration
#   scripts/estate_backup.sh buckets          the buckets the store holds, one a line
#
# Each half is also a subcommand of its own: backup-databases, backup-store, restore-databases, restore-store,
# credentials, store-events; and `store <aws s3api arguments>` runs one call against the store as its administrator.
# BUCKETS (space-separated) limits backup-store and restore-store to those buckets.
#
# Every subcommand refuses to run unless the release is in its read-only window (`readOnlyWindow: true`, rolled out), in
# which nothing writes to the stores. Those that copy or restore also wait until every credential vended before the window
# has expired, because until then a client can still write or delete objects.
#
# The databases' roles and the catalog's database come from the postgres fixture's provisioning, so they must exist before
# a restore. A restore refuses a bucket that holds objects unless RESTORE_REPLACE=1, which deletes them first.
#
# KUBECONFIG must name the cluster. The dumps hold the estate's records and are written 0600.
set -euo pipefail
cd "$(dirname "$0")/.."

# No profile, key or endpoint of the caller's may send a copy or a restore to another store.
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_PROFILE AWS_DEFAULT_PROFILE AWS_ENDPOINT_URL \
  AWS_ENDPOINT_URL_S3 AWS_CONFIG_FILE AWS_SHARED_CREDENTIALS_FILE AWS_DEFAULT_REGION AWS_REGION AWS_CA_BUNDLE \
  AWS_ROLE_ARN AWS_WEB_IDENTITY_TOKEN_FILE AWS_ROLE_SESSION_NAME AWS_CONTAINER_CREDENTIALS_FULL_URI \
  AWS_CONTAINER_CREDENTIALS_RELATIVE_URI AWS_CONTAINER_AUTHORIZATION_TOKEN AWS_EC2_METADATA_DISABLED
export AWS_EC2_METADATA_DISABLED=true

: "${KUBECONFIG:?name the cluster: this script defaults to none}"
RELEASE="${RELEASE:-rask}"
STORE_ENDPOINT="${STORE_ENDPOINT:?name the object store (e.g. http://rask-rustfs:9000)}"
POSTGRES_POD="${POSTGRES_POD:-$RELEASE-postgres-0}"
POSTGRES_SUPERUSER="${POSTGRES_SUPERUSER:-lance}"
DATABASES=("${OPENFGA_DATABASE:-openfga}" "${CATALOG_DATABASE:-catalog}")
# The rustfs fixture's CronJob that puts every bucket's event configuration.
STORE_EVENTS_CRONJOB="${STORE_EVENTS_CRONJOB:-$RELEASE-rustfs-bucket-events}"
RESTORE_REPLACE="${RESTORE_REPLACE:-0}"
BUCKETS="${BUCKETS:-}"

umask 077
SCRATCH="$(mktemp -d)"
trap 'rm -rf "${SCRATCH:?}"' EXIT
STORE_SESSION=""

# store_session: point the aws CLI at the store, signing with its root pair.
store_session() {
  [ -n "$STORE_SESSION" ] && return 0
  local secret="$RELEASE-object-store-root" access secret_key
  access="$(kubectl get secret "$secret" -o jsonpath='{.data.object-store-access-key}' | base64 -d)"
  secret_key="$(kubectl get secret "$secret" -o jsonpath='{.data.object-store-secret-key}' | base64 -d)"
  [ -n "$access" ] && [ -n "$secret_key" ] || { echo "!! Secret $secret holds no store root pair" >&2; return 1; }
  printf '[default]\naws_access_key_id = %s\naws_secret_access_key = %s\n' "$access" "$secret_key" >"$SCRATCH/credentials"
  # RustFS serves path-style only, unless it is given its domains.
  printf '[default]\nregion = us-east-1\ns3 =\n  addressing_style = path\n' >"$SCRATCH/config"
  export AWS_SHARED_CREDENTIALS_FILE="$SCRATCH/credentials" AWS_CONFIG_FILE="$SCRATCH/config" AWS_ENDPOINT_URL="$STORE_ENDPOINT"
  STORE_SESSION=1
}

# digests <dir>: every file under <dir> as `<key>\t<size>\t<sha256>`, sorted by key. A directory marker (a key ending
# in `/`) carries no bytes and is left out.
digests() {
  (cd "$1" && find . -type f -printf '%P\0' | LC_ALL=C sort -z | while IFS= read -r -d '' key; do
    printf '%s\t%s\t%s\n' "$key" "$(stat -c %s -- "$key")" "$(sha256sum -- "$key" | cut -d' ' -f1)"
  done)
}

# bucket_names: every bucket the store holds, one per line, or those BUCKETS names; fails when the store cannot be listed.
bucket_names() {
  local names
  names="$(aws s3api list-buckets --query 'Buckets[].Name' --output text)"
  names="$(printf '%s\n' "$names" | tr '\t' '\n' | sed '/^$/d;/^None$/d')"
  if [ -n "$BUCKETS" ]; then
    printf '%s\n' "$names" | grep -Fx -f <(tr ' ' '\n' <<<"$BUCKETS" | sed '/^$/d') || true
  else
    printf '%s\n' "$names"
  fi
}

# object_count <bucket>: how many objects <bucket> holds, directory markers included.
object_count() {
  local count
  # shellcheck disable=SC2016 # a JMESPath literal, read by aws and not by the shell
  count="$(aws s3api list-objects-v2 --bucket "$1" --query 'length(Contents || `[]`)' --output text)"
  printf '%s\n' "$count"
}

# window_state <deployment> <env flag>: refuse unless <deployment> runs with <env flag> true in every pod, and no pod of
# an older template runs. Readiness is not checked, because a restore starts from pods that are unready for want of
# their stores.
window_state() {
  local deploy="$RELEASE-$1" flag="$2" value generation observed replicas updated revision current stale
  value="$(kubectl get deploy "$deploy" -o jsonpath="{.spec.template.spec.containers[*].env[?(@.name==\"$flag\")].value}")"
  [ "$value" = true ] || { echo "!! $deploy is not in the read-only window (readOnlyWindow: true): refusing to copy or restore a moving estate" >&2; return 1; }
  generation="$(kubectl get deploy "$deploy" -o jsonpath='{.metadata.generation}')"
  observed="$(kubectl get deploy "$deploy" -o jsonpath='{.status.observedGeneration}')"
  replicas="$(kubectl get deploy "$deploy" -o jsonpath='{.spec.replicas}')"
  updated="$(kubectl get deploy "$deploy" -o jsonpath='{.status.updatedReplicas}')"
  [ "$generation" = "$observed" ] && [ "${updated:-0}" = "$replicas" ] ||
    { echo "!! $deploy has not rolled into the window: generation $generation observed $observed, $updated of $replicas replicas updated" >&2; return 1; }
  revision="$(kubectl get deploy "$deploy" -o jsonpath='{.metadata.annotations.deployment\.kubernetes\.io/revision}')"
  current="$(kubectl get rs -o jsonpath="{range .items[?(@.metadata.ownerReferences[0].name==\"$deploy\")]}{.metadata.annotations.deployment\.kubernetes\.io/revision} {.metadata.labels.pod-template-hash}{\"\n\"}{end}" | awk -v r="$revision" '$1 == r {print $2}')"
  [ -n "$current" ] || { echo "!! $deploy names revision $revision and no ReplicaSet of it" >&2; return 1; }
  stale="$(kubectl get pods -o jsonpath="{range .items[?(@.metadata.ownerReferences[0].kind==\"ReplicaSet\")]}{.metadata.ownerReferences[0].name} {.metadata.labels.pod-template-hash}{\"\n\"}{end}" | awk -v d="$deploy-" -v h="$current" '$1 == d $2 && $2 != h')"
  [ -z "$stale" ] || { echo "!! pods of $deploy from before the window still run: $stale" >&2; return 1; }
}

# vended_expired: wait until every credential vended before the window has expired.
#
# A session lives for `vending.ttlSeconds`, or for the store's shortest session if that is longer, since a store may
# lengthen a shorter request (STORE_MIN_SESSION_SECONDS, 900 s on AWS STS and RustFS 1.0.3).
#
# The wait counts from when the last old pod of the catalog and of its rows Deployment stopped. A Deployment's Progressing condition turns to
# NewReplicaSetAvailable after the old pods were scaled down, and each stops within its termination grace. If the rollout
# has not completed, the wait counts from now, because window_state has already found no old pod.
vended_expired() {
  local deploy="$RELEASE-catalog" ttl floor="${STORE_MIN_SESSION_SECONDS:-900}" grace life reason updated stopped anchor=0 until now
  ttl="$(kubectl get deploy "$deploy" -o jsonpath='{.spec.template.spec.containers[*].env[?(@.name=="LANCE_VENDING_TTL_SECONDS")].value}')"
  [ -n "$ttl" ] || { echo "!! $deploy names no LANCE_VENDING_TTL_SECONDS" >&2; return 1; }
  grace="$(kubectl get deploy "$deploy" -o jsonpath='{.spec.template.spec.terminationGracePeriodSeconds}')"
  life=$((ttl > floor ? ttl : floor))
  now="$(date +%s)"
  for deploy in "$RELEASE-catalog" "$RELEASE-catalog-rows"; do
    reason="$(kubectl get deploy "$deploy" -o jsonpath='{.status.conditions[?(@.type=="Progressing")].reason}')"
    updated="$(kubectl get deploy "$deploy" -o jsonpath='{.status.conditions[?(@.type=="Progressing")].lastUpdateTime}')"
    if [ "$reason" = NewReplicaSetAvailable ] && [ -n "$updated" ]; then
      stopped=$(($(date -d "$updated" +%s) + ${grace:-30}))
    else
      stopped="$now"
    fi
    anchor=$((stopped > anchor ? stopped : anchor))
  done
  until=$((anchor + life))
  if [ "$now" -lt "$until" ]; then
    echo "==> waiting $((until - now)) s for every credential vended before the window to expire (vending.ttlSeconds $ttl, the store's shortest session $floor s)"
    sleep $((until - now))
  fi
}

window_rolled() {
  window_state catalog LANCE_MAINTENANCE_READ_ONLY
  window_state catalog-rows LANCE_MAINTENANCE_READ_ONLY
  window_state maintenance-worker MAINTENANCE_READ_ONLY
}

in_window() {
  window_rolled
  vended_expired
  # A window that closed during the wait may have vended again.
  window_rolled
}

backup_databases() {
  local dir="$1/postgres" db
  mkdir -p "$dir"
  for db in "${DATABASES[@]}"; do
    kubectl exec "$POSTGRES_POD" -- pg_dump --username "$POSTGRES_SUPERUSER" --dbname "$db" --format custom >"$dir/$db.dump"
    echo "==> dumped database $db: $(wc -c <"$dir/$db.dump") bytes"
  done
}

backup_store() {
  local dir="$1/store" bucket names
  store_session
  mkdir -p "$dir"
  names="$(bucket_names)"
  [ -n "$names" ] || { echo "!! the store holds no bucket to back up" >&2; return 1; }
  for bucket in $names; do
    # The catalog marks the warehouse that holds a bucket in its tags. A bucket with none answers NoSuchTagSet.
    if ! aws s3api get-bucket-tagging --bucket "$bucket" >"$dir/$bucket.tags.json" 2>"$SCRATCH/tags.err"; then
      grep -q NoSuchTagSet "$SCRATCH/tags.err" || { cat "$SCRATCH/tags.err" >&2; return 1; }
      rm -f "${dir:?}/${bucket:?}.tags.json"
    fi
    mkdir -p "$dir/$bucket"
    aws s3 sync "s3://$bucket" "$dir/$bucket" --only-show-errors
    object_tags "$bucket" "$dir/$bucket" >"$dir/$bucket.object-tags"
    digests "$dir/$bucket" >"$dir/$bucket.listing"
    # `aws s3 sync` can skip an object and exit 0, so the copy is compared with the store's own listing.
    if ! diff <(stored_objects "$bucket") <(cut -f1,2 "$dir/$bucket.listing") >"$SCRATCH/copy.diff"; then
      echo "!! the copy of bucket $bucket is not what the store lists (< the store, > the copy):" >&2
      head -40 "$SCRATCH/copy.diff" >&2
      return 1
    fi
    echo "==> copied bucket $bucket: $(wc -l <"$dir/$bucket.listing") objects, $(wc -l <"$dir/$bucket.object-tags") with tags$([ -f "$dir/$bucket.tags.json" ] && echo ", its tags")"
  done
}

# stored_objects <bucket>: every object the store lists in <bucket> as `<key>\t<size>`, sorted by key, without directory
# markers, as `digests` lists a copy.
stored_objects() {
  aws s3api list-objects-v2 --bucket "$1" --query 'Contents[].[Key, Size]' --output text |
    awk -F'\t' '$0 != "None" && $1 !~ /\/$/ {print $1 "\t" $2}' | LC_ALL=C sort
}

# object_tags <bucket> <copy>: `<key>\t<TagSet JSON>` of every object of <copy> that carries tags.
object_tags() {
  local key tags
  (cd "$2" && find . -type f -printf '%P\n' | LC_ALL=C sort) | while IFS= read -r key; do
    tags="$(aws s3api get-object-tagging --bucket "$1" --key "$key" --query 'TagSet' --output json)"
    [ "$tags" = "[]" ] || printf '%s\t%s\n' "$key" "$(tr -d '\n' <<<"$tags")"
  done
}

restore_databases() {
  local dir="$1/postgres" db
  for db in "${DATABASES[@]}"; do
    [ -s "$dir/$db.dump" ] || { echo "!! no dump of database $db in $dir" >&2; return 1; }
    # One transaction, so any error undoes it, such as a role the dump names and the server lacks.
    kubectl exec -i "$POSTGRES_POD" -- pg_restore --username "$POSTGRES_SUPERUSER" --dbname "$db" \
      --clean --if-exists --single-transaction --exit-on-error <"$dir/$db.dump"
    echo "==> restored database $db"
  done
}

restore_bucket() {
  local dir="$1" bucket="$2" held key tags
  if aws s3api head-bucket --bucket "$bucket" 2>/dev/null; then
    held="$(object_count "$bucket")"
    if [ "$held" != 0 ]; then
      [ "$RESTORE_REPLACE" = 1 ] || { echo "!! bucket $bucket holds $held objects: refusing to restore over them (RESTORE_REPLACE=1 replaces them)" >&2; return 1; }
      aws s3 rm "s3://${bucket:?}" --recursive --only-show-errors
      echo "==> emptied bucket $bucket of its $held objects"
    fi
  else
    aws s3api create-bucket --bucket "$bucket" >/dev/null
  fi
  if [ -f "$dir/$bucket.tags.json" ]; then
    aws s3api put-bucket-tagging --bucket "$bucket" --tagging "file://$dir/$bucket.tags.json"
  else
    aws s3api delete-bucket-tagging --bucket "$bucket"
  fi
  mkdir -p "$dir/$bucket"
  aws s3 cp "$dir/$bucket" "s3://$bucket" --recursive --only-show-errors
  while IFS=$'\t' read -r key tags; do
    aws s3api put-object-tagging --bucket "$bucket" --key "$key" --tagging "{\"TagSet\": $tags}"
  done <"$dir/$bucket.object-tags"
  rm -rf "${SCRATCH:?}/readback"
  mkdir -p "$SCRATCH/readback"
  aws s3 sync "s3://$bucket" "$SCRATCH/readback" --only-show-errors
  if ! diff <(digests "$SCRATCH/readback") "$dir/$bucket.listing" >"$SCRATCH/listing.diff"; then
    echo "!! bucket $bucket does not hold what the backup does (< the store, > the backup):" >&2
    head -40 "$SCRATCH/listing.diff" >&2
    return 1
  fi
  if ! diff <(object_tags "$bucket" "$SCRATCH/readback") "$dir/$bucket.object-tags" >"$SCRATCH/tags.diff"; then
    echo "!! bucket $bucket's object tags are not as backed up:" >&2
    head -20 "$SCRATCH/tags.diff" >&2
    return 1
  fi
  rm -rf "${SCRATCH:?}/readback"
  echo "==> restored bucket $bucket: $(wc -l <"$dir/$bucket.listing") objects, read back equal by key, size and SHA-256$([ -f "$dir/$bucket.tags.json" ] && echo ", its tags")"
}

restore_store() {
  local dir="$1/store" bucket held=() standing listed names
  compgen -G "$dir/*.listing" >/dev/null || { echo "!! no bucket in $dir" >&2; return 1; }
  store_session
  for listed in "$dir"/*.listing; do
    bucket="$(basename "$listed" .listing)"
    if [ -n "$BUCKETS" ] && ! tr ' ' '\n' <<<"$BUCKETS" | grep -qx "$bucket"; then
      continue
    fi
    held+=("$bucket")
    restore_bucket "$dir" "$bucket"
  done
  names="$(bucket_names)"
  for standing in $names; do
    printf '%s\n' "${held[@]}" | grep -qx "$standing" ||
      echo "==> bucket $standing is not in the backup: made after the restore point, it is left for the audit (orphan_buckets)"
  done
}

# credentials: issue every consumer a new database credential, since a login issued before the restore may not exist on
# the restored server. The annotation makes each ExternalSecret sync now, and `status.syncedResourceVersion` changes
# once it has.
credentials() {
  local names name before
  names="$(kubectl get externalsecret -o jsonpath='{range .items[?(@.spec.dataFrom[0].sourceRef.generatorRef.kind=="VaultDynamicSecret")]}{.metadata.name}{"\n"}{end}')"
  [ -n "$names" ] || { echo "!! no ExternalSecret issues a database credential" >&2; return 1; }
  declare -A synced
  for name in $names; do
    synced[$name]="$(kubectl get externalsecret "$name" -o jsonpath='{.status.syncedResourceVersion}')"
    kubectl annotate externalsecret "$name" "force-sync=$(date +%s%N)" --overwrite >/dev/null
  done
  for name in $names; do
    local waited=0 now refreshed
    before="${synced[$name]}"
    until now="$(kubectl get externalsecret "$name" -o jsonpath='{.status.syncedResourceVersion}')" && [ "$now" != "$before" ] &&
      [ "$(kubectl get externalsecret "$name" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')" = True ]; do
      [ "$waited" -lt 120 ] || { echo "!! $name issued no credential in 120 s:" >&2; kubectl get externalsecret "$name" -o jsonpath='{.status.conditions}' >&2; return 1; }
      sleep 2
      waited=$((waited + 2))
    done
    refreshed="$(kubectl get externalsecret "$name" -o jsonpath='{.status.refreshTime}')"
    echo "==> $name holds a credential issued at $refreshed"
  done
}

# store_events: run the event configuration's CronJob now, so the buckets the restore made send events before its next run.
store_events() {
  local job
  kubectl get cronjob "$STORE_EVENTS_CRONJOB" >/dev/null 2>&1 || { echo "==> no $STORE_EVENTS_CRONJOB: the store's event configuration is the platform's"; return 0; }
  job="$STORE_EVENTS_CRONJOB-restore-$(date +%s)"
  kubectl create job "$job" --from="cronjob/$STORE_EVENTS_CRONJOB" >/dev/null
  kubectl wait --for=condition=Complete "job/$job" --timeout=180s >/dev/null
  echo "==> $(kubectl logs "job/$job" --tail=1)"
}

# empty_dir <dir>: refuse a directory that holds something, which a restore would take for part of this backup.
empty_dir() {
  if [ -e "$1" ] && [ -n "$(find "$1" -mindepth 1 -print -quit)" ]; then
    echo "!! $1 is not empty: a backup goes into a directory of its own" >&2
    return 1
  fi
  mkdir -p "$1"
}

usage() {
  echo "usage: $0 backup|restore|backup-databases|backup-store|restore-databases|restore-store <dir> | credentials | store-events | buckets | store <aws s3api args>" >&2
  exit 2
}

# dev_fixtures: refuse a cluster whose Postgres and object store are not the development fixtures.
dev_fixtures() {
  local server="${POSTGRES_POD%-0}" store="$RELEASE-rustfs" root="$RELEASE-object-store-root"
  [ "$(kubectl get statefulset "$server" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/component}' 2>/dev/null)" = postgres ] ||
    { echo "!! no StatefulSet $server of the postgres fixture: this script runs only against the development fixtures" >&2; return 1; }
  kubectl get statefulset "$store" -o name >/dev/null 2>&1 ||
    { echo "!! no StatefulSet $store of the rustfs fixture: this script runs only against the development fixtures" >&2; return 1; }
  kubectl get secret "$root" -o name >/dev/null 2>&1 ||
    { echo "!! no Secret $root, the rustfs fixture's root pair: this script runs only against the development fixtures" >&2; return 1; }
}

# Call each step as a plain command: `set -e` does not act inside a function called from an && list.
step="${1:-}"
dir="${2:-}"
case "$step" in
  backup | restore | backup-databases | backup-store | restore-databases | restore-store) [ -n "$dir" ] || usage ;;
  credentials | store-events | buckets | store) ;;
  *) usage ;;
esac
dev_fixtures
case "$step" in
  backup | restore | backup-databases | backup-store | restore-databases | restore-store) in_window ;;
  *) window_rolled ;;
esac
case "$step" in
  backup)
    empty_dir "$dir"
    backup_databases "$dir"
    backup_store "$dir"
    ;;
  restore)
    restore_databases "$dir"
    restore_store "$dir"
    credentials
    store_events
    ;;
  backup-databases)
    empty_dir "$dir/postgres"
    backup_databases "$dir"
    ;;
  backup-store)
    empty_dir "$dir/store"
    backup_store "$dir"
    ;;
  restore-databases) restore_databases "$dir" ;;
  restore-store) restore_store "$dir" ;;
  credentials) credentials ;;
  store-events) store_events ;;
  buckets)
    store_session
    bucket_names
    ;;
  store)
    shift
    store_session
    aws s3api "$@"
    ;;
esac
