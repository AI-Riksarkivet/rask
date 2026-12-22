#!/usr/bin/env bash
# Run shellcheck over every shell script under scripts/ and deploy/, and fail on a script that does not set pipefail:
# without it a command that fails upstream of a pipe goes unnoticed. A script another file sources is exempt, because the
# option would change its caller's. An `sh` script is not: the busybox and dash of the fixtures' images take pipefail too.
set -euo pipefail
cd "$(dirname "$0")/.."

SHELLCHECK="${SHELLCHECK:-shellcheck}"
mapfile -t scripts < <(find scripts deploy -name '*.sh' -type f | sort)
[ "${#scripts[@]}" -gt 0 ] || { echo "!! no shell script under scripts/ or deploy/: is this the repository root?" >&2; exit 1; }

"$SHELLCHECK" --external-sources --source-path=scripts "${scripts[@]}"

# The files that can source a script.
mapfile -t sourcers < <(find scripts deploy .dagger .github -type f \( -name '*.sh' -o -name '*.go' -o -name '*.yml' -o -name '*.yaml' \) | sort)
sourcers+=(Makefile)
# A comment that names a script does not source it.
code=$(grep -hvE '^[[:space:]]*(#|//)' "${sourcers[@]}")
sourced=0
missing=()
for script in "${scripts[@]}"; do
  name=$(basename "$script")
  if grep -qE "^([^#]*[;&|({[:space:]])?(\\.|source)[[:space:]]+[^#]*[/\"]${name//./\\.}([\"[:space:]]|$)" <<<"$code"; then
    sourced=$((sourced + 1))
    continue
  fi
  grep -qE '^set -[a-z]*o pipefail' "$script" || missing+=("$script")
done
if [ "${#missing[@]}" -gt 0 ]; then
  printf '!! %s is sourced by no file, so it runs as a program, and does not set -o pipefail\n' "${missing[@]}" >&2
  exit 1
fi
echo "shellcheck: ${#scripts[@]} scripts clean; the $((${#scripts[@]} - sourced)) not sourced set pipefail"
