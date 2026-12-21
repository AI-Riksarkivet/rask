#!/usr/bin/env bash
# Every shell script under scripts/ and deploy/, judged by shellcheck, and every one that is not sourced setting
# pipefail: without it a pipeline answers with its last command's status, so a producer that failed upstream of a filter
# passes (docs/agents/lessons.md, "A pipe eats the exit code"). A script is sourced when another file sources it by its
# path (`. "<dir>/<name>.sh"` or `source`), and sets no option of its own, since that would change its caller's; every
# other script is run as a program, whether a kernel reads its `#!` line or a caller names its shell (`sh <script>`, a
# container's args), so the `#!` line does not decide. `sh` takes pipefail too: measured 2026-12-21 on the fixture
# images' own, busybox (openbao/openbao:2.2.0) and dash (postgres:19.0), a failed producer fails the pipe under it.
# Run by `make lint` on the binary `make shellcheck` exports, and by `dagger call lint` on the same pinned image.
set -euo pipefail
cd "$(dirname "$0")/.."

SHELLCHECK="${SHELLCHECK:-shellcheck}"
mapfile -t scripts < <(find scripts deploy -name '*.sh' -type f | sort)
[ "${#scripts[@]}" -gt 0 ] || { echo "!! no shell script under scripts/ or deploy/: is this the repository root?" >&2; exit 1; }

"$SHELLCHECK" --external-sources --source-path=scripts "${scripts[@]}"

# Every file that can source a script: the scripts themselves, the Makefile, the Dagger module and the workflows.
mapfile -t sourcers < <(find scripts deploy .dagger .github -type f \( -name '*.sh' -o -name '*.go' -o -name '*.yml' -o -name '*.yaml' \) | sort)
sourcers+=(Makefile)
# A comment naming a script sources nothing, so whole-line comments go and a match starts before any `#`.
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
