#!/usr/bin/env bash
# Run helm against the cluster the caller means. Call it instead of helm: `upgrade --install` on the wrong cluster does
# not fail, it installs there.
#
# RASK_EXPECT_CONTEXT is the context the caller means. A call that kubectl would send to another one is refused. Unset,
# nothing is checked.
set -euo pipefail

# These need no cluster, and a host being set up has none yet.
case "${1:-}" in
  template|lint|repo|dependency|dep|show|version|env|create|package|search|pull|plugin|completion|help|"")
    exec helm "$@"
    ;;
esac

# Default to the k3s estate, unless the caller expects a context that kubeconfig does not hold: a kind lane expects
# `kind-<cluster>`, which kind writes to ~/.kube/config.
_k3s="$HOME/.kube/k3s.yaml"
if [[ -z "${KUBECONFIG:-}" && -r "$_k3s" ]]; then
  if [[ -z "${RASK_EXPECT_CONTEXT:-}" ]] \
     || [[ "$(KUBECONFIG="$_k3s" kubectl config current-context 2>/dev/null || true)" == "${RASK_EXPECT_CONTEXT}" ]]; then
    export KUBECONFIG="$_k3s"
  fi
fi

if [[ -n "${RASK_EXPECT_CONTEXT:-}" ]]; then
  actual="$(kubectl config current-context 2>/dev/null || echo '<none>')"
  if [[ "$actual" != "$RASK_EXPECT_CONTEXT" ]]; then
    echo "!! refusing to '$1' against context '$actual' — this caller declared RASK_EXPECT_CONTEXT='$RASK_EXPECT_CONTEXT'" >&2
    echo "   KUBECONFIG=${KUBECONFIG:-<unset, kubectl default>}" >&2
    if [[ -n "${KUBECONFIG:-}" && ! -r "${KUBECONFIG}" ]]; then
      echo "   (that kubeconfig is not readable, so NO context can resolve — this is a missing file, not a wrong cluster)" >&2
    fi
    exit 1
  fi
fi

exec helm "$@"
