# shellcheck shell=bash
# Sourced by scripts/upgrade_from_previous.sh and scripts/backup_restore.sh. Set WORK, a directory for its files, first. A
# script that calls `forward` must call `stop_forwards` when it exits.

# A log line that fails a lane: an error, in the services' format (`lakehouse.process.log_handler`) or uvicorn's, or at any
# level a report that a change was made and the record it owed was not.
HELD_ERROR=' (ERROR|CRITICAL) |^(ERROR|CRITICAL):| — (event_not_owed|provenance_not_recorded|event_owed_not_marked|rename_undoing_not_recorded|trash_refusal_not_recorded|maintenance_drift_counts_not_recorded)( |$)'

FORWARDS=()
stop_forwards() {
  for pid in "${FORWARDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  FORWARDS=()
}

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

# held_errors <RFC 3339 time> <pod>...: fail when a pod logged a HELD_ERROR line since <time>. It prints each such line and
# the exception names of the traceback after it, but not the database driver's statement and parameters, which hold the
# request's values.
held_errors() {
  local after="$1" pod found=0
  shift
  for pod in "$@"; do
    if ! kubectl logs "$pod" --all-containers --since-time="$after" --tail=-1 >"$WORK/held-$pod.log" 2>&1; then
      echo "!! $pod's log could not be read:" >&2; cat "$WORK/held-$pod.log" >&2; found=1; continue
    fi
    if grep -qE "$HELD_ERROR" "$WORK/held-$pod.log"; then
      echo "!! $pod logged an error:" >&2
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
