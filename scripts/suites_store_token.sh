# shellcheck shell=bash
# Sourced by scripts/e2e_live.sh and scripts/e2e_stack.sh.

# suites_store_token <release>: print a two-hour token of the ServiceAccount `rask-e2e-suites` for the audience the
# release's store trusts. A suite exchanges it at the store's STS, so no suite holds the store's root pair. It fails when
# the release names no audience or the token cannot be issued.
suites_store_token() {
  local release="$1" audience
  audience="$("$(dirname "${BASH_SOURCE[0]}")/helm.sh" get values "$release" --all -o json \
    | python3 -c 'import json, sys; print(json.load(sys.stdin)["objectStore"]["identity"]["audience"])')" || return 1
  [ -n "$audience" ] || return 1
  kubectl create token rask-e2e-suites --audience "$audience" --duration 2h
}
