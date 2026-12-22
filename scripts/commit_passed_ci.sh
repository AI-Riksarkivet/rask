#!/usr/bin/env bash
# Fail unless the push of <commit> to main has a successful run of ci.yml. The first job of release.yml runs this, and the
# jobs that publish wait for it.
#
#   scripts/commit_passed_ci.sh <full commit id>     needs gh, with a token that may read this repository's Actions runs
set -euo pipefail

commit="${1:?usage: $0 <full commit id>}"
# Only a push to main counts. A pull request runs the ci.yml of its own branch, which may check nothing, and a release's
# tag starts a run of its own.
runs="$(gh api --method GET 'repos/{owner}/{repo}/actions/workflows/ci.yml/runs' \
  -f head_sha="$commit" -f branch=main -f event=push --jq '.workflow_runs[] | "\(.conclusion // .status) \(.html_url)"')"

if ! grep '^success ' <<<"$runs"; then
  echo "!! no successful CI run for the push of $commit to main, so nothing is released from it. Its runs:" >&2
  echo "${runs:-none}" >&2
  exit 1
fi
