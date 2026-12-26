# shellcheck shell=bash
# Sourced by scripts/install_from_empty.sh and scripts/gitops_from_empty.sh, from the repository root.

# install_stack_fixtures [<extra helm args for the dex fixture>...]: install the fixtures rask needs, in order. BUS_SIGNER,
# the image of the bus's signer, runs the bus in operator mode, as `make k3s-up` does. Without it the bus admits anyone.
install_stack_fixtures() {
  scripts/fixtures.sh external-secrets
  scripts/fixtures.sh nats ${BUS_SIGNER:+-- --set nats.auth.server=true --set-string "signer.image=$BUS_SIGNER"}
  scripts/fixtures.sh dex "$@"
  scripts/fixtures.sh openbao
  # Postgres turns Ready only once rask is installed, which is what fills the secret store its passwords come from.
  scripts/fixtures.sh postgres
  scripts/fixtures.sh rustfs ${BUS_SIGNER:+-- --set-string events.busCa=rask-nats-ca}
}

# start_job_recorder <dir>: record each Job pod's state and logs into <dir> while the install runs, because a Job that
# exhausts its backoff has its pod deleted, and the log with it. Sets RECORDER to the recorder's PID.
start_job_recorder() {
  local dir="$1"
  ( while sleep 3; do
      for p in $(kubectl get pods -l batch.kubernetes.io/job-name -o jsonpath='{.items[*].metadata.name}' 2>/dev/null); do
        {
          kubectl get pod "$p" -o jsonpath='{range .status.initContainerStatuses[*]}{.name} restarts={.restartCount} last={.lastState.terminated.reason}/{.lastState.terminated.exitCode} now={.state.terminated.reason}/{.state.terminated.exitCode}{"\n"}{end}{range .status.containerStatuses[*]}{.name} restarts={.restartCount} last={.lastState.terminated.reason}/{.lastState.terminated.exitCode} now={.state.terminated.reason}/{.state.terminated.exitCode}{"\n"}{end}'
          for c in $(kubectl get pod "$p" -o jsonpath='{.spec.initContainers[*].name} {.spec.containers[*].name}'); do
            echo "[$c, previous attempt]"; kubectl logs "$p" -c "$c" --previous --tail=40 2>/dev/null || true
            echo "[$c]"; kubectl logs "$p" -c "$c" --tail=40 2>/dev/null || true
          done
        } > "$dir/$p.tmp" 2>&1 && mv "$dir/$p.tmp" "$dir/$p"
      done
    done ) &
  # shellcheck disable=SC2034 # read by the sourcing script, whose exit trap stops the recorder
  RECORDER=$!
}

# print_cluster_state <job log dir>: what a failed install left, with the Job logs start_job_recorder kept.
print_cluster_state() {
  local dir="$1"
  kubectl get pods -A -o wide || true
  kubectl get jobs -o wide || true
  kubectl get externalsecrets -o custom-columns='NAME:.metadata.name,READY:.status.conditions[0].status,REASON:.status.conditions[0].reason,MESSAGE:.status.conditions[0].message' 2>/dev/null || true
  for p in $(kubectl get pods -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[*].ready}{"\n"}{end}' | awk '/false/ || NF==1 {print $1}'); do
    echo "--- NOT READY: $p"
    kubectl describe pod "$p" 2>/dev/null | sed -n '/Events:/,$p' | head -15 || true
    kubectl logs "$p" --all-containers --tail=40 2>/dev/null || true
  done
  for f in "$dir"/*; do [ -f "$f" ] && { echo "--- JOB POD (recorded during the install): ${f##*/}"; cat "$f"; }; done
  return 0
}
